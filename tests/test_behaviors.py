"""Behavioral coverage for decisions the seam suite exercises only in part.

The 6.0 refactor rewrote the modules under test and rewrote the suite in
the same change, so what survived proves the new code agrees with the new
tests. These are the decisions whose absence a released defect then found:
who may run an agent here, what a trigger store does to a table it shares,
which declared plugin is safe to install, and what happens when a selector
names nothing. Each class notes the behavior it holds, not the function it
calls, so a later refactor can move the code without deleting the check.
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import hashlib
import io
import importlib
import json
import os
import re
import runpy
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import venv
import warnings
import zipfile
from datetime import datetime, timedelta, timezone
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from unittest import mock

from agents_live import agent, deploy, obs, paths, plugins, runtime, state
from agents_live.agent import port, providers
from agents_live.cli import lifecycle, resolve
from agents_live.cli.component_updates import _upgrade_runtime, run_command as component_command
from agents_live.cli.commands import (
    doctor,
    install_generation,
    install_release,
    internal,
    ownership as ownership_command,
    start,
    stop,
    uninstall,
    upgrade,
)
from agents_live.obs import qlog
from agents_live.obs.events import append as append_event
from agents_live.agent.values import McpServer, RawOutput, Request, ResolvedSpec
from agents_live.dispatch import Firing, dispatch
from agents_live.runtime import ChildResult, ProcessRef, Subscription
from agents_live.runtime import artifacts
from agents_live.runtime.hosts import crontab as crontasks
from agents_live.runtime.hosts import system as hostruntime
from agents_live.runtime.hosts import windows as windowshost
from agents_live.runtime.hosts.memory import MemoryHost
from agents_live.runtime.hosts.posix import PosixHost, PosixTriggerStore
from agents_live.runtime.hosts.windows import WindowsProcesses
from agents_live.state import ownership
from agents_live.state import registry as repos

REPOSITORY = Path(__file__).resolve().parents[1]

sys.path.insert(0, str(REPOSITORY))
from tests.host_safety import (
    allow_native_runtime, assert_real_host_state_untouched, isolated_host, native_guard)

_ISOLATED_HOMES = {
    "XDG_STATE_HOME": "state",
    "XDG_DATA_HOME": "data",
    "XDG_CONFIG_HOME": "config",
}


# The installation root is host-global and is read before anything a test
# arranges: on a developer machine that already runs a self-managed
# installation, the ownership refusal answers first and tests that never
# mention deployment fail. Isolate it for the whole module; classes that
# arrange their own root still override this one.
_INSTALL_ROOT: tempfile.TemporaryDirectory | None = None
_PREVIOUS_INSTALL_ROOT: str | None = None
_PREVIOUS_CONFIG_HOME: str | None = None


@unittest.skipUnless(os.name == "nt", "Windows bootstrap")
class TestWindowsBootstrap(unittest.TestCase):
    def test_fresh_uv_and_empty_inventory_complete_in_supported_shells(self):
        compiler = shutil.which("powershell")
        self.assertIsNotNone(compiler)
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            environment = {
                key: value for key, value in os.environ.items()
                if key.upper() != "PSMODULEPATH"
            }
            source = root / "UvFixture.cs"
            source.write_text('''
using System;
using System.IO;
using System.Reflection;
public class UvFixture {
    public static int Main(string[] args) {
        if (args.Length == 1 && args[0] == "--version") {
            Console.WriteLine("agents-live 6.9.2rc4");
            return 0;
        }
        if (args.Length > 1 && args[1] == "list") {
            Console.Error.WriteLine("No tools installed");
            return 0;
        }
        if (args.Length > 1 && args[1] == "run") {
            int index = Array.IndexOf(args, "--install-root");
            string directory = Path.Combine(args[index + 1], "current", "Scripts");
            Directory.CreateDirectory(directory);
            File.Copy(Assembly.GetExecutingAssembly().Location,
                      Path.Combine(directory, "agents-live.exe"), true);
            return 0;
        }
        return 42;
    }
}
''', encoding="utf-8")
            fixture = root / "uv-fixture.exe"
            compiled = subprocess.run(
                [compiler, "-NoProfile", "-Command",
                 "Add-Type -Path $env:FIXTURE_SOURCE -OutputAssembly "
                 "$env:FIXTURE_EXE -OutputType ConsoleApplication"],
                env={**environment, "FIXTURE_SOURCE": str(source),
                     "FIXTURE_EXE": str(fixture)},
                capture_output=True, text=True, timeout=60)
            self.assertEqual(0, compiled.returncode, compiled.stderr)
            script = root / "bootstrap-test.ps1"
            script.write_text('''
$ErrorActionPreference = 'Stop'
function Get-Command {
    param([string]$Name, $ErrorAction)
    if ($Name -eq 'uv') { return $null }
    Microsoft.PowerShell.Core\\Get-Command -Name $Name -ErrorAction $ErrorAction
}
function Invoke-RestMethod {
    param($Uri, $Headers, [switch]$UseBasicParsing)
    @{
        tag_name = 'v6.9.2rc4'; draft = $false; prerelease = $true
        assets = @(@{
            name = 'agents_live-6.9.2rc4-py3-none-any.whl'
            state = 'uploaded'; size = 1
            digest = 'sha256:2d711642b726b04401627ca9fbac32f5c8530fb1903cc4db02258717921a4881'
            browser_download_url = 'https://github.com/johnshew/agents-live/releases/download/v6.9.2rc4/agents_live-6.9.2rc4-py3-none-any.whl'
        })
    }
}
function Invoke-WebRequest {
    param($Uri, $OutFile, [switch]$UseBasicParsing)
    if ($Uri -eq 'https://astral.sh/uv/install.ps1') {
        Set-Content -LiteralPath $OutFile -Value @'
$bin = Join-Path $env:USERPROFILE '.local\\bin'
New-Item -ItemType Directory -Force -Path $bin | Out-Null
Copy-Item -LiteralPath $env:FIXTURE_EXE -Destination (Join-Path $bin 'uv.exe')
'@
    } else {
        [IO.File]::WriteAllText($OutFile, 'x')
    }
}
& $env:BOOTSTRAP_SCRIPT -Version '6.9.2rc4'
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
agents-live --version
exit $LASTEXITCODE
''', encoding="utf-8")
            shells = [compiler]
            if shell := shutil.which("pwsh"):
                shells.append(shell)
            for index, shell in enumerate(shells):
                with self.subTest(shell=Path(shell).name):
                    home = root / str(index)
                    result = subprocess.run(
                        [shell, "-NoProfile", "-ExecutionPolicy", "Bypass",
                         "-File", str(script)],
                        env={**environment, "USERPROFILE": str(home),
                             "AGENTS_LIVE_INSTALL_ROOT": str(home / "install"),
                             "AGENTS_LIVE_RELEASE_API": "",
                             "AGENTS_LIVE_RELEASE_DOWNLOAD_ROOT": "",
                             "FIXTURE_EXE": str(fixture),
                             "BOOTSTRAP_SCRIPT": str(REPOSITORY / "install.ps1")},
                        capture_output=True, text=True, timeout=60)
                    self.assertEqual(0, result.returncode,
                                     result.stdout + result.stderr)
                    self.assertIn("Agents Live is ready:", result.stdout)
                    self.assertEqual(2, result.stdout.count("agents-live 6.9.2rc4"))


def setUpModule() -> None:
    guard = native_guard()
    guard.__enter__()
    unittest.addModuleCleanup(guard.__exit__, None, None, None)
    unittest.addModuleCleanup(assert_real_host_state_untouched)
    global _INSTALL_ROOT, _PREVIOUS_INSTALL_ROOT, _PREVIOUS_CONFIG_HOME
    _PREVIOUS_INSTALL_ROOT = os.environ.get(deploy.layout.ENV_INSTALL_ROOT)
    _PREVIOUS_CONFIG_HOME = os.environ.get("XDG_CONFIG_HOME")
    _INSTALL_ROOT = tempfile.TemporaryDirectory()
    isolated_root = Path(_INSTALL_ROOT.name)
    os.environ[deploy.layout.ENV_INSTALL_ROOT] = str(isolated_root / "install")
    os.environ["XDG_CONFIG_HOME"] = str(isolated_root / "config")


def tearDownModule() -> None:
    if _PREVIOUS_INSTALL_ROOT is None:
        os.environ.pop(deploy.layout.ENV_INSTALL_ROOT, None)
    else:
        os.environ[deploy.layout.ENV_INSTALL_ROOT] = _PREVIOUS_INSTALL_ROOT
    if _PREVIOUS_CONFIG_HOME is None:
        os.environ.pop("XDG_CONFIG_HOME", None)
    else:
        os.environ["XDG_CONFIG_HOME"] = _PREVIOUS_CONFIG_HOME
    if _INSTALL_ROOT is not None:
        _INSTALL_ROOT.cleanup()


PROVIDER_SPEND: dict[str, str | None] = {
    "claude": '{"result": "done", "total_cost_usd": 0.42}',
    "codex": None,
    "copilot": '{"type": "session.usage_checkpoint", '
               '"data": {"totalNanoAiu": 42000000000}}',
    "fake": None,
}
"""Vendor output that reports spend, or ``None`` for a provider with none."""


class TempRepository(unittest.TestCase):
    """The seam suite's fixture: a temp project with the user homes moved."""

    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name).resolve()
        (self.root / "Agents").mkdir()
        self.previous_repo = os.environ.get("AGENTS_LIVE_REPO")
        os.environ["AGENTS_LIVE_REPO"] = str(self.root)
        self.previous_root_cache = (
            paths._cached_default_root, paths._cached_default_source)
        paths._cached_default_root = None
        paths._cached_default_source = None
        self.previous_homes = {
            name: os.environ.get(name) for name in _ISOLATED_HOMES}
        for name, directory in _ISOLATED_HOMES.items():
            os.environ[name] = str(self.root / directory)

    def tearDown(self) -> None:
        if self.previous_repo is None:
            os.environ.pop("AGENTS_LIVE_REPO", None)
        else:
            os.environ["AGENTS_LIVE_REPO"] = self.previous_repo
        (paths._cached_default_root,
         paths._cached_default_source) = self.previous_root_cache
        for name, value in self.previous_homes.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value
        self.temporary.cleanup()

    def skill(self, name: str, metadata: list[str], *,
              root: Path | None = None) -> Path:
        directory = (root or self.root) / "Agents" / name
        directory.mkdir(parents=True)
        (directory / "SKILL.md").write_text("\n".join([
            "---",
            f"name: {name}",
            "description: A portable test definition.",
            "metadata:",
            '  agents-live.schema-version: "1"',
            *[f"  {line}" for line in metadata],
            "---",
            "Do the work.",
            "",
        ]), encoding="utf-8")
        return directory


class TestComponentUpdates(TempRepository):
    """Component maintenance never replaces active work or loses rollback."""

    def setUp(self) -> None:
        super().setUp()
        from agents_live.cli import component_updates as updates
        from agents_live.state import user_config
        self.updates = updates
        self.config = user_config
        _, self.host = self.enterContext(isolated_host(self.root))
        self.enterContext(mock.patch.object(updates, "__version__", "1.0.0"))
        self.enterContext(mock.patch.dict(providers._providers, {}, clear=True))
        self.checker = mock.Mock(return_value="2.0.0")
        self.upgrader = mock.Mock()
        self.runner = mock.Mock(return_value="2.0.0")

    def maintain(self, **kwargs):
        return self.updates.maintain(
            now=kwargs.pop("now", 100000), latest_runtime=self.checker,
            upgrade_runtime=self.upgrader, runner=self.runner, **kwargs)

    def settings(self, **values):
        self.config.write_sections({"updates": values})

    def plugin(self):
        from agents_live.agent.values import ProviderUpdate

        class CustomProvider(providers.ProviderBase):
            name = "custom-provider"
            capabilities = agent.ProviderCapabilities(frozenset({"plan"}))
            cli = agent.ProviderCli(
                executable="custom-cli", probe_argv=("--version",),
                updates=((hostruntime.id(), ProviderUpdate(
                    ("custom-registry", "latest"),
                    ("custom-updater", "{version}"),
                )),),
            )
        providers.register(CustomProvider())

    def test_auto_check_off_policies_and_cooldown(self):
        for policy, checks, upgrades in (
                ("auto", 1, 1), ("check", 1, 0), ("off", 0, 0)):
            with self.subTest(policy=policy):
                self.updates.state_path().unlink(missing_ok=True)
                self.checker.reset_mock()
                self.upgrader.reset_mock()
                self.settings(agents_live=policy)
                result = self.maintain()
                self.assertTrue(result["ok"])
                self.assertEqual(checks, self.checker.call_count)
                self.assertEqual(upgrades, self.upgrader.call_count)
                self.maintain()
                self.assertEqual(checks, self.checker.call_count)
                self.assertEqual(upgrades, self.upgrader.call_count)

    def test_busy_run_across_unregistered_repos_defers_then_retries_cached(self):
        lock = paths.repo_state_dir(self.root / "other") / "locks" / "active.lock"
        lock.parent.mkdir(parents=True)
        lock.write_text(json.dumps({"pid": os.getpid()}), encoding="ascii")
        first = self.maintain()
        self.assertEqual("deferred", first["results"]["agents-live"])
        self.upgrader.assert_not_called()
        lock.unlink()
        second = self.maintain()
        self.assertEqual("updated", second["results"]["agents-live"])
        self.upgrader.assert_called_once_with("2.0.0")
        self.checker.assert_called_once()

    def test_unreadable_lock_and_provider_child_defer_without_replacement(self):
        lock = paths.repo_state_dir(self.root) / "locks" / "active.lock"
        lock.parent.mkdir(parents=True)
        lock.write_text("partial", encoding="ascii")
        self.assertEqual("deferred", self.maintain()["status"])
        lock.unlink()
        self.host.supervisor.spawn_detached(("provider",), role="provider-child")
        self.assertEqual("deferred", self.maintain()["status"])
        self.upgrader.assert_not_called()

    def test_update_lock_prevents_even_checking(self):
        with hostruntime.exclusive_lock(paths.state_home() / "component-updates.lock"):
            result = self.maintain(force=True)
        self.assertEqual("deferred", result["status"])
        self.checker.assert_not_called()
        self.upgrader.assert_not_called()

    def test_plugin_override_auto_is_idle_and_blocks_new_run_admission(self):
        self.plugin()
        self.settings(agents_live="off", provider_default="off",
                      providers={"custom-cli": "auto"})
        installed = ["1.0.0"]

        def run(argv):
            if argv[0] == "custom-updater":
                with self.assertRaises(hostruntime.LockBusy), handoff.gate():
                    pass
                result = dispatch(Firing(str(self.root), "not-yet-loaded", "manual"))
                self.assertEqual("skipped", result.status)
                self.assertEqual("runtime-activation", result.message)
                installed[0] = argv[1]
                return ""
            return installed[0] if argv[0] == "custom-cli" else "2.0.0"

        from agents_live.runtime import handoff
        self.runner.side_effect = run
        result = self.maintain()
        self.assertEqual("updated", result["results"]["custom-cli"])
        self.assertEqual("2.0.0", self.updates.cached()["custom-cli"].installed)
        self.checker.assert_not_called()

    def test_plugin_defaults_check_explicit_apply_and_dry_run(self):
        self.plugin()
        self.settings(agents_live="off")
        current = ["1.0.0"]

        def run(argv):
            if argv[0] == "custom-updater":
                current[0] = argv[1]
                return ""
            return current[0] if argv[0] == "custom-cli" else "2.0.0"

        self.runner.side_effect = run
        self.assertEqual("available", self.maintain()["results"]["custom-cli"])
        self.assertEqual("1.0.0", current[0])
        self.assertEqual("would-update",
                         self.maintain(apply=True, dry_run=True)["results"]["custom-cli"])
        self.assertEqual("1.0.0", current[0])
        self.assertEqual("updated",
                         self.maintain(apply=True)["results"]["custom-cli"])
        self.assertEqual("2.0.0", current[0])

    def test_codex_prerelease_is_reported_without_applying(self):
        from agents_live.agent.providers.codex import CodexProvider

        providers.register(CodexProvider())
        self.settings(agents_live="off", providers={"codex": "auto"})
        self.runner.side_effect = ["codex 0.159.0", '"0.176.0-alpha.9-win32-x64"']
        result = self.maintain()
        self.assertTrue(result["ok"])
        self.assertEqual("non-stable", result["results"]["codex"])
        self.assertEqual(2, self.runner.call_count)
        with mock.patch.dict(os.environ, {"AGENTS_LIVE_JSON": "1"}), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(0, doctor.main(["--all-repos"]))
        payload = json.loads(output.getvalue())
        self.assertTrue(payload["ok"])
        check = next(item for item in payload["checks"] if item["check"] == "component updates")
        self.assertTrue(check["ok"])
        self.assertIn("non-stable", check["detail"])
        codex = check["component_updates"]["codex"]
        self.assertEqual("0.159.0", codex["installed"])
        self.assertEqual("0.176.0-alpha.9-win32-x64", codex["available"])
        self.assertIsNone(codex["error"])

    def test_copilot_numeric_revisions_are_stable_and_ordered(self):
        from agents_live.agent.providers.copilot import CopilotProvider

        providers.register(CopilotProvider())
        self.settings(agents_live="off")
        for latest, expected in (
                ("1.0.123-0", "current"),
                ("1.0.127-0", "current"),
                ("1.0.127-2", "available")):
            with self.subTest(latest=latest):
                self.runner.side_effect = ["1.0.127-1.", json.dumps(latest)]
                result = self.maintain(force=True)
                self.assertTrue(result["ok"])
                self.assertEqual(expected, result["results"]["copilot"])
                self.assertEqual("1.0.127-1", result["components"]["copilot"]["installed"])
                self.assertEqual(latest, result["components"]["copilot"]["available"])

    def test_failure_is_persisted_and_backed_off(self):
        self.upgrader.side_effect = RuntimeError("staged health verification failed")
        self.assertFalse(self.maintain()["ok"])
        state = self.updates.cached()["agents-live"]
        self.assertEqual(100000, state.attempted_at)
        self.assertEqual("failed", state.result)
        self.assertIn("health verification failed", state.error)
        self.assertEqual("1.0.0", state.installed)
        self.maintain()
        self.upgrader.assert_called_once()
        self.checker.assert_called_once()

    def test_failed_runtime_activation_restores_previous_generation(self):
        old, new = [
            deploy.generation.build(
                version, populate=lambda target: target.mkdir(parents=True),
                validate=lambda target: None)
            for version in ("1.0.0", "2.0.0")]
        deploy.generation.activate(old)
        self.upgrader.side_effect = lambda _: install_generation.activate_generation(
            new, idle_only=True)
        with (
            mock.patch.object(hostruntime, "process_command_lines",
                              return_value=[(os.getpid(), "test")]),
            mock.patch.object(install_generation, "_maintain",
                              side_effect=[RuntimeError("new runtime unhealthy"), None]),
        ):
            result = self.maintain()
        selected, _, _ = deploy.pointer.status(deploy.layout.current_path())
        self.assertEqual("1.0.0", selected.generation)
        self.assertFalse(result["ok"])
        self.assertIn("new runtime unhealthy", self.updates.cached()["agents-live"].error)

    def test_run_starting_during_staging_prevents_atomic_activation(self):
        old, new = [
            deploy.generation.build(
                version, populate=lambda target: target.mkdir(parents=True),
                validate=lambda target: None)
            for version in ("1.0.0", "2.0.0")]
        deploy.generation.activate(old)

        def stage(_):
            lock = paths.repo_state_dir(self.root) / "locks" / "new.lock"
            lock.parent.mkdir(parents=True)
            lock.write_text(json.dumps({"pid": os.getpid()}), encoding="ascii")
            install_generation.activate_generation(new, idle_only=True)

        self.upgrader.side_effect = stage
        result = self.maintain()
        self.assertTrue(result["ok"])
        self.assertEqual("deferred", result["status"])
        self.assertIsNone(self.updates.cached()["agents-live"].error)
        selected, _, _ = deploy.pointer.status(deploy.layout.current_path())
        self.assertEqual("1.0.0", selected.generation)

    def test_status_and_quick_doctor_read_only_cached_results(self):
        from agents_live.cli.commands import status
        self.upgrader.side_effect = RuntimeError("retained failure")
        self.maintain()
        self.checker.reset_mock()
        self.runner.reset_mock()
        with (
            mock.patch.dict(os.environ, {"AGENTS_LIVE_JSON": "1"}),
            mock.patch.object(doctor, "_quick", return_value={"check": "health", "ok": True}),
            contextlib.redirect_stdout(io.StringIO()) as output,
        ):
            self.assertEqual(0, status.main([]))
            payload = json.loads(output.getvalue())
            self.assertIn("retained failure", payload["component_updates"]["agents-live"]["error"])
            output.seek(0)
            output.truncate()
            self.assertEqual(0, doctor.main(["--quick"]))
            self.assertIn("retained failure", output.getvalue())
            payload = json.loads(output.getvalue())
            self.assertTrue(payload["ok"])
            check = next(item for item in payload["checks"]
                         if item["check"] == "component updates")
            self.assertFalse(check["ok"])
            self.assertTrue(check["advisory"])
            self.assertIn("last check=", check["detail"])
            self.assertIn("available=2.0.0", check["detail"])
        with (
            mock.patch.dict(os.environ, {"AGENTS_LIVE_JSON": "0"}),
            mock.patch.object(doctor.update_check, "interactive", return_value=False),
            contextlib.redirect_stdout(io.StringIO()) as output,
        ):
            self.assertEqual(0, doctor.main(["--all-repos"]))
            self.assertIn("WARNING: component updates:", output.getvalue())
            self.assertIn("retained failure", output.getvalue())
        self.checker.assert_not_called()
        self.runner.assert_not_called()

    def test_manual_cli_json_and_policy_off(self):
        command = importlib.import_module("agents_live.cli.main")
        self.settings(agents_live="off", provider_default="off")
        with mock.patch.dict(os.environ, {"AGENTS_LIVE_JSON": "1"}), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(0, command.main(["updates", "--apply", "--dry-run", "--json"]))
        payload = json.loads(output.getvalue())
        self.assertEqual("off", payload["results"]["agents-live"])
        self.assertIsNone(self.updates.cached()["agents-live"].attempted_at)

    def test_windows_npm_shim_is_updated_but_native_install_is_not_converted(self):
        from agents_live.agent.values import ProviderUpdate
        self.plugin()
        provider = providers.get("custom-provider")
        provider.cli = replace(provider.cli, updates=((hostruntime.WINDOWS, ProviderUpdate(
            ("custom-registry", "latest"),
            ("custom-updater", "{version}"),
            npm_package="@example/custom",
        )),))
        self.settings(agents_live="off", providers={"custom-cli": "auto"})
        npm = self.root / "npm"
        npm.mkdir()
        shim = npm / "custom-cli.cmd"
        shim.write_text('@echo off\nnode "%~dp0\\node_modules\\@example\\custom\\cli.js" %*\n',
                        encoding="utf-8")
        native = self.root / "native" / "custom-cli.exe"
        native.parent.mkdir()
        native.write_bytes(b"native fixture")
        for executable, expected in ((shim, "updated"), (native, "failed")):
            with self.subTest(executable=executable.name):
                self.updates.state_path().unlink(missing_ok=True)
                current = ["1.0.0"]
                updates = []

                def run(argv):
                    if argv == ("npm", "root", "--global"):
                        return str(npm / "node_modules")
                    if argv[0] == "custom-updater":
                        updates.append(argv)
                        current[0] = argv[1]
                        return ""
                    return current[0] if argv[0] == "custom-cli" else "2.0.0"

                self.runner.side_effect = run
                with (
                    mock.patch.object(hostruntime, "id", return_value=hostruntime.WINDOWS),
                    mock.patch.object(shutil, "which", return_value=str(executable)),
                ):
                    result = self.maintain()
                self.assertEqual(expected, result["results"]["custom-cli"])
                self.assertEqual(expected == "updated", bool(updates))

    def test_missing_provider_is_not_installed_and_check_failure_backs_off(self):
        self.plugin()
        self.settings(agents_live="off")
        self.runner.side_effect = FileNotFoundError("missing custom-cli")
        result = self.maintain()
        self.assertTrue(result["ok"])
        self.assertEqual("not-installed", result["results"]["custom-cli"])
        self.upgrader.assert_not_called()
        self.runner.assert_called_once()
        self.maintain()
        self.runner.assert_called_once()
        self.updates.state_path().unlink()
        self.runner.reset_mock()
        self.runner.side_effect = TimeoutError("registry unavailable")
        self.assertFalse(self.maintain()["ok"])
        self.maintain()
        self.runner.assert_called_once()
        self.assertIn("registry unavailable", self.updates.cached()["custom-cli"].error)

    def test_runtime_staging_preserves_plugin_dependencies_without_pinning_old_runtime(self):
        from types import SimpleNamespace
        wheel = self.root / "agents_live-2.0.0-py3-none-any.whl"
        built = deploy.generation.Generation("2.0.0", self.root / "generation", "verified")
        artifact = SimpleNamespace(
            name=wheel.name, sha256="a" * 64, version="2.0.0")
        plugin = SimpleNamespace(entry_file=self.root / "plugin.py")
        with (
            mock.patch.object(deploy.ownership, "describe", return_value=SimpleNamespace(
                self_managed=True, contested=False)),
            mock.patch.object(upgrade, "_compatibility_errors", return_value=()),
            mock.patch.object(plugins, "union", return_value={"custom": plugin}),
            mock.patch.object(plugins, "requirements",
                              return_value=("agents-live", "example-dependency")),
            mock.patch.object(self.updates.importlib.metadata, "version",
                              return_value="3.2.1") as installed_version,
            mock.patch.object(deploy.release_artifact, "resolve", return_value=artifact),
            mock.patch.object(deploy.release_artifact, "verified_download",
                              return_value=contextlib.nullcontext(wheel)),
            mock.patch.object(deploy.generation, "load",
                              side_effect=deploy.generation.GenerationError("not built")),
            mock.patch.object(install_generation, "install", return_value=built) as install,
            mock.patch.object(install_generation, "validate") as validate,
            mock.patch.object(install_generation, "activate_generation") as activate,
            mock.patch.object(self.updates, "run_command", return_value="") as runner,
        ):
            _upgrade_runtime("2.0.0")
        self.assertEqual(("example-dependency==3.2.1",),
                         install.call_args.kwargs["plugin_requirements"])
        installed_version.assert_called_once_with("example-dependency")
        validate.assert_called_once_with(built)
        activate.assert_called_once_with(built, idle_only=True)
        self.assertEqual(("-I", "-c"), runner.call_args.args[0][1:3])

    def test_malformed_update_policies_disable_unattended_checks_and_apply(self):
        self.plugin()
        config = self.config.config_path()
        config.parent.mkdir(parents=True, exist_ok=True)
        for content in (
            '[updates]\nagents_live = "of"\nprovider_default = "off"\n',
            'updates = "off"\n',
            '[updates]\nagents_live = "off"\nprovider_default = "auto"\n'
            '[updates.providers]\ncustom-cli = "atuo"\n',
            '[updates]\nagents_live = "off"\nprovider_default = "atuo"\n',
            '[updates]\nagents_live = "off"\nprovider_default = "auto"\n'
            'providers = "off"\n',
        ):
            with self.subTest(config=content):
                self.updates.state_path().unlink(missing_ok=True)
                config.write_text(content, encoding="utf-8")
                self.checker.reset_mock()
                self.runner.reset_mock()
                self.upgrader.reset_mock()
                result = self.maintain()
                self.assertTrue(result["warnings"])
                self.checker.assert_not_called()
                self.runner.assert_not_called()
                self.upgrader.assert_not_called()
                self.assertTrue(all(value == "off" for value in result["results"].values()))

    def test_future_cache_timestamps_do_not_suppress_checks_after_clock_rollback(self):
        for field in ("checked_at", "attempted_at"):
            with self.subTest(field=field):
                self.updates.state_path().unlink(missing_ok=True)
                self.maintain(apply=False)
                document = json.loads(self.updates.state_path().read_text(encoding="utf-8"))
                document["components"]["agents-live"][field] = 100001
                self.updates.state_path().write_text(json.dumps(document), encoding="utf-8")
                self.checker.reset_mock()
                self.maintain(apply=False, now=99999)
                self.checker.assert_called_once()
                self.assertEqual(99999, self.updates.cached()["agents-live"].checked_at)
                self.maintain(apply=False, now=100000)
                self.checker.assert_called_once()

    def test_corrupt_cache_is_quarantined_once_and_maintenance_recovers(self):
        self.settings(agents_live="check")
        for content in ("{", '{"format":1,"components":[]}'):
            with self.subTest(content=content):
                path = self.updates.state_path()
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(content, encoding="utf-8")
                previous = set(path.parent.glob(path.name + ".*.corrupt"))
                with self.assertRaises(ValueError):
                    self.updates.snapshot()
                self.checker.reset_mock()
                result = self.maintain()
                self.assertTrue(result["ok"])
                self.assertTrue(any("quarantined" in warning for warning in result["warnings"]))
                quarantined, = set(path.parent.glob(path.name + ".*.corrupt")) - previous
                self.assertEqual(content, quarantined.read_text(encoding="utf-8"))
                self.assertEqual("available", self.updates.cached()["agents-live"].result)
                self.maintain()
                self.checker.assert_called_once()
                self.upgrader.assert_not_called()

    def test_unreadable_cache_is_reported_without_quarantining_it(self):
        with mock.patch.object(Path, "read_text", side_effect=PermissionError("denied")), \
                mock.patch.object(Path, "replace") as quarantine:
            with self.assertRaisesRegex(ValueError, "state unreadable"):
                self.maintain()
        quarantine.assert_not_called()
        self.checker.assert_not_called()
        self.upgrader.assert_not_called()

    def test_failed_release_is_not_reapplied_until_newer_or_explicit_manual_retry(self):
        def fail_update(version):
            in_flight = self.updates.cached()["agents-live"]
            self.assertEqual("updating", in_flight.result)
            self.assertEqual(version, in_flight.failed_version)
            raise RuntimeError("unhealthy release")

        for recovery in ("newer", "manual"):
            with self.subTest(recovery=recovery):
                self.updates.state_path().unlink(missing_ok=True)
                self.checker.return_value = "2.0.0"
                self.upgrader.reset_mock()
                self.upgrader.side_effect = fail_update
                self.assertFalse(self.maintain()["ok"])
                self.assertEqual("2.0.0", self.updates.cached()["agents-live"].failed_version)
                later = 100000 + self.updates.FAILURE_INTERVAL + 1
                result = self.maintain(now=later)
                self.assertEqual("blocked", result["results"]["agents-live"])
                self.assertIn("unhealthy release", result["components"]["agents-live"]["error"])
                self.upgrader.assert_called_once_with("2.0.0")
                self.upgrader.side_effect = None
                if recovery == "newer":
                    self.checker.return_value = "3.0.0"
                    result = self.maintain(now=later + self.updates.CHECK_INTERVAL + 1)
                else:
                    result = self.maintain(now=later + 1, apply=True, force=True)
                self.assertEqual("updated", result["results"]["agents-live"])
                self.assertEqual(2, self.upgrader.call_count)
                self.assertIsNone(self.updates.cached()["agents-live"].failed_version)

    def test_only_old_unparseable_locks_age_out_never_live_run_locks(self):
        from agents_live.dispatch import _LOCK_MAX_AGE_SECONDS
        lock = paths.repo_state_dir(self.root) / "locks" / "active.lock"
        lock.parent.mkdir(parents=True)
        now = int(time.time())
        for content, age, expected in (
            ("partial", 0, "deferred"),
            ("partial", -1, "deferred"),
            ("partial", _LOCK_MAX_AGE_SECONDS, "deferred"),
            ("partial", _LOCK_MAX_AGE_SECONDS + 1, "updated"),
            (json.dumps({"pid": os.getpid()}), _LOCK_MAX_AGE_SECONDS + 1, "deferred"),
        ):
            with self.subTest(content=content, age=age):
                self.updates.state_path().unlink(missing_ok=True)
                self.upgrader.reset_mock()
                lock.write_text(content, encoding="ascii")
                os.utime(lock, (now - age, now - age))
                with mock.patch.object(self.updates.time, "time", return_value=now):
                    result = self.maintain()
                self.assertEqual(expected, result["results"]["agents-live"])
                self.assertEqual(expected == "updated", bool(self.upgrader.call_count))
                self.assertTrue(lock.is_file())

    def test_update_command_runners_never_inherit_project_cwd_or_npmrc(self):
        (self.root / ".npmrc").write_text("update-notifier=false\n", encoding="utf-8")
        script = (
            "import json,os; from pathlib import Path; "
            "print(json.dumps({'cwd':os.getcwd(),'npmrc':Path('.npmrc').exists()}))")
        with contextlib.chdir(self.root), mock.patch.object(
                self.updates.shutil, "which", return_value=sys.executable):
            outputs = (
                component_command(("interpreter", "-c", script)),
                install_generation._run(
                    [sys.executable, "-c", script], step="test cwd isolation", capture=True),
            )
        for output in outputs:
            result = json.loads(output)
            self.assertNotEqual(self.root, Path(result["cwd"]))
            self.assertFalse(result["npmrc"])
            self.assertFalse(Path(result["cwd"]).exists())

    def test_install_generation_maintain_survives_live_detached_child(self):
        """Generation maintenance uses a stable cwd so live watchers never trigger WinError 32 (#696)."""
        marker = self.root / "detached-child.json"
        generation = deploy.generation.Generation(
            "9.9.6", self.root / "versions" / "9.9.6", validated=True)
        child_script = (
            "import json, os, time\n"
            "from pathlib import Path\n"
            f"Path({str(marker)!r}).write_text("
            "json.dumps({'pid': os.getpid(), 'cwd': os.getcwd()}), encoding='utf-8')\n"
            "time.sleep(30)\n"
        )
        maintain_script = (
            "import sys\n"
            "from agents_live.runtime.hosts import system\n"
            f"system.spawn_detached([sys.executable, '-c', {child_script!r}])\n"
        )
        real_run = install_generation._run
        recorded_cwds: list[Path | str | None] = []

        def fake_maintain_run(command, *, step, capture=False, cwd=None):
            self.assertEqual(
                ["internal", "maintain", "--skip-updates"], command[1:])
            recorded_cwds.append(cwd)
            return real_run(
                [sys.executable, "-c", maintain_script],
                step=step,
                capture=capture,
                cwd=cwd,
            )

        pid = None
        try:
            with (
                tempfile.TemporaryDirectory(prefix="agents-live-caller-") as caller_dir,
                contextlib.chdir(caller_dir),
                mock.patch.dict(os.environ, {"PYTHONPATH": str(REPOSITORY / "src")}),
                mock.patch.object(install_generation, "_run", side_effect=fake_maintain_run),
            ):
                install_generation._maintain(generation)
            self.assertEqual([Path.home()], recorded_cwds)
            deadline = time.monotonic() + 10.0
            while not marker.is_file() and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertTrue(marker.is_file(), "detached child did not report its cwd")
            info = json.loads(marker.read_text(encoding="utf-8"))
            pid = info["pid"]
            self.assertTrue(hostruntime.is_alive(pid))
            self.assertEqual(Path.home().resolve(), Path(info["cwd"]).resolve())
        finally:
            if pid is not None and hostruntime.is_alive(pid):
                hostruntime.terminate(pid, grace_s=0.1)

    def test_dry_run_refreshes_cache_without_installing_and_says_so(self):
        command = importlib.import_module("agents_live.cli.main")
        with mock.patch.object(self.updates, "_runtime_latest", return_value="2.0.0"), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(0, command.main(["updates", "--apply", "--dry-run", "--json"]))
        result = json.loads(output.getvalue())
        self.assertIn("cache", result["notice"])
        self.assertIn("nothing", result["notice"])
        self.assertEqual("would-update", result["results"]["agents-live"])
        state = self.updates.cached()["agents-live"]
        self.assertEqual("2.0.0", state.available)
        self.assertIsNotNone(state.checked_at)
        self.assertIsNone(state.attempted_at)
        self.upgrader.assert_not_called()


class TestOwnershipEnforcement(TempRepository):
    """Who may run an agent on this host.

    The seam suite reaches these paths with ``ownership.owns`` replaced by
    a stub, which proves the caller branches but never that the matcher
    decides correctly. A matcher that answered True for a value it could
    not parse would run another host's agents here and pass that suite.
    """

    def _registry_project(self, temporary: str, name: str) -> tuple[Path, str]:
        root = Path(temporary).resolve()
        (root / ".agents-live.toml").write_text(
            'ownership = "registry"\n', encoding="utf-8")
        self.skill(name, [
            'agents-live.selector: "fake"',
            'agents-live.schedule: "0 9 * * *"',
        ], root=root)
        spec = agent.load(name, root=root)
        state.replace(root, {spec.identifier})
        return root, spec.identifier

    def _collect(self, root: Path, owners: dict[str, str]):
        host = MemoryHost()
        previous = runtime.current()
        runtime.configure(host)
        try:
            with (
                mock.patch.object(lifecycle.repos, "load", return_value={
                    "repos": {"registry": str(root)},
                    "default_repo": "registry",
                }),
                mock.patch.object(
                    ownership, "load_owners", return_value=owners),
            ):
                return lifecycle.collect(persist=False)
        finally:
            runtime.configure(previous)

    def test_this_runtime_keeps_the_agents_it_owns(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root, identifier = self._registry_project(temporary, "mine")
            collected = self._collect(
                root, {"mine": ownership.current_owner_id()})
        self.assertIn(
            f"agent:{identifier}",
            {item.target for item in collected.subscriptions})

    def test_an_unclaimed_agent_keeps_running_here(self) -> None:
        """Absent from the registry is unclaimed, not owned elsewhere.

        Conflating the two stops every agent in a project that has not
        assigned any of them.
        """
        with tempfile.TemporaryDirectory() as temporary:
            root, identifier = self._registry_project(temporary, "unclaimed")
            collected = self._collect(root, {})
        self.assertIn(
            f"agent:{identifier}",
            {item.target for item in collected.subscriptions})

    def test_another_runtimes_agent_is_not_installed_here(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root, identifier = self._registry_project(temporary, "theirs")
            other = f"otherhost/wsl/{'a' * 32}"
            self.assertNotEqual(other, ownership.current_owner_id())
            collected = self._collect(root, {"theirs": other})
        self.assertNotIn(
            f"agent:{identifier}",
            {item.target for item in collected.subscriptions})

    def test_an_unmatchable_owner_value_is_treated_as_someone_elses(self) -> None:
        """No uuid means not ours, whatever produced the value.

        A truncated write, a hand edit, and a badly merged entry all read
        the same way, so there is no repair path to maintain: an operator
        resolves them by claiming the agent.
        """
        for value in (
            "just-a-hostname",
            "host/runtime",
            "host/runtime/",
            "host/runtime/not-a-uuid",
            "host/runtime/" + "a" * 31,
            "",
        ):
            with self.subTest(value=value):
                self.assertFalse(ownership.owns(value))
        self.assertTrue(ownership.owns(ownership.WILDCARD))
        self.assertTrue(ownership.owns(ownership.current_owner_id()))

    def test_a_renamed_host_keeps_its_agents(self) -> None:
        """Matching reads the uuid part only.

        Two WSL distros on one machine share a hostname by default, so a
        hostname match would make them one owner; a rename would make one
        owner into two.
        """
        identity = ownership.owner_uuid(ownership.current_owner_id())
        self.assertTrue(identity)
        self.assertTrue(ownership.owns(f"renamed/otherdistro/{identity}"))
        self.assertEqual(
            "renamed/otherdistro",
            ownership.display_owner(f"renamed/otherdistro/{identity}"))

    def test_a_malformed_declaration_abstains_rather_than_going_local(self) -> None:
        """A corrupted config must never silently flip to run-everything-here."""
        (self.root / ".agents-live.toml").write_text(
            'ownership = "loclal"\n', encoding="utf-8")
        with self.assertRaises(ownership.OwnershipUnavailableError) as caught:
            ownership.mode(self.root)
        self.assertIn("registry", str(caught.exception))

    def test_an_absent_declaration_is_local_without_reading_a_registry(self) -> None:
        self.assertEqual("local", ownership.mode(self.root))
        self.assertTrue(ownership.local_only(self.root))
        with mock.patch.object(ownership, "_require_backend") as backend:
            self.assertEqual({}, ownership.load_owners(root=self.root))
        backend.assert_not_called()

    def test_doctor_provider_health_follows_local_started_eligibility(self):
        self.skill("provider-agent", [
            'agents-live.selector: "claude"',
            'agents-live.schedule: "0 9 * * *"',
        ])
        spec = agent.load("provider-agent", root=self.root)
        (self.root / ".agents-live.toml").write_text(
            'ownership = "registry"\n', encoding="utf-8")
        previous = runtime.current()
        runtime.configure(MemoryHost())
        self.addCleanup(runtime.configure, previous)
        for owner in (ownership.current_owner_id(), "*", None,
                      "otherhost/windows/" + "a" * 32):
            for started in (False, True):
                with self.subTest(local=owner is None or ownership.owns(owner),
                                  wildcard=owner == "*", started=started):
                    state.replace(self.root, {spec.identifier} if started else set())
                    owners = {} if owner is None else {spec.name: owner}
                    output = io.StringIO()
                    with (
                        mock.patch.object(repos, "load", return_value={
                            "repos": {"test": str(self.root)}}),
                        mock.patch.object(ownership, "load_owners", return_value=owners),
                        mock.patch.object(ownership, "validate_registry"),
                        mock.patch.object(hostruntime, "id", return_value="windows"),
                        mock.patch.object(hostruntime, "pin_executable", side_effect=
                                          hostruntime.ExecutableNotFound("CLI absent")),
                        mock.patch.object(doctor, "_git_index_check", return_value=None),
                        mock.patch.object(doctor, "_health_payload", return_value=None),
                        mock.patch.object(doctor.update_check, "interactive", return_value=False),
                        contextlib.redirect_stdout(output),
                    ):
                        code = doctor.main([])
                    eligible = owner is None or ownership.owns(owner)
                    self.assertEqual(int(started and eligible), code, output.getvalue())
                    if eligible and not started:
                        self.assertIn("on-demand", output.getvalue())
                        self.assertIn("CLI absent", output.getvalue())
                    elif not eligible:
                        self.assertNotIn("provider CLI claude", output.getvalue())

    def test_doctor_keeps_unavailable_ownership_a_hard_failure(self):
        self.skill("provider-agent", ['agents-live.selector: "claude"'])
        (self.root / ".agents-live.toml").write_text(
            'ownership = "registry"\n', encoding="utf-8")
        state.replace(self.root, set())
        previous = runtime.current()
        runtime.configure(MemoryHost())
        self.addCleanup(runtime.configure, previous)
        output = io.StringIO()
        unavailable = ownership.OwnershipUnavailableError("registry unavailable")
        with (
            mock.patch.object(repos, "load", return_value={
                "repos": {"test": str(self.root)}}),
            mock.patch.object(ownership, "load_owners", side_effect=unavailable),
            mock.patch.object(ownership, "validate_registry", side_effect=unavailable),
            mock.patch.object(hostruntime, "id", return_value="windows"),
            mock.patch.object(hostruntime, "pin_executable", side_effect=
                              hostruntime.ExecutableNotFound("CLI absent")) as probe,
            mock.patch.object(doctor, "_git_index_check", return_value=None),
            mock.patch.object(doctor, "_health_payload", return_value=None),
            mock.patch.object(doctor.update_check, "interactive", return_value=False),
            contextlib.redirect_stdout(output),
        ):
            code = doctor.main([])
        self.assertEqual(1, code, output.getvalue())
        self.assertIn("registry unavailable", output.getvalue())
        probe.assert_not_called()

    def test_doctor_requires_local_duplicate_and_adopted_agent_providers(self):
        self.skill("provider-agent", [
            'agents-live.selector: "claude"',
            'agents-live.schedule: "0 9 * * *"',
        ])
        spec = agent.load("provider-agent", root=self.root)
        previous = runtime.current()
        host = MemoryHost()
        runtime.configure(host)
        self.addCleanup(runtime.configure, previous)
        subscription = Subscription.create(
            scope=f"repo:{self.root}", target=f"agent:{spec.identifier}",
            kind="schedule", trigger="0 9 * * *")
        host.trigger_store.install(host.render(subscription))
        for duplicate in (False, True):
            with self.subTest(duplicate=duplicate):
                if duplicate:
                    self.skill("provider-agent", ['agents-live.selector: "claude"'],
                               root=self.root / "extra")
                    (self.root / ".agents-live.toml").write_text(
                        'agent_directories = ["Agents", "extra/Agents"]\n',
                        encoding="utf-8")
                    state.replace(self.root, {spec.identifier})
                else:
                    self.assertFalse(state.load(self.root).initialized)
                output = io.StringIO()
                with (
                    mock.patch.object(repos, "load", return_value={
                        "repos": {"test": str(self.root)}}),
                    mock.patch.object(hostruntime, "id", return_value="windows"),
                    mock.patch.object(hostruntime, "pin_executable", side_effect=
                                      hostruntime.ExecutableNotFound("CLI absent")),
                    mock.patch.object(doctor, "_git_index_check", return_value=None),
                    mock.patch.object(doctor, "_health_payload", return_value=None),
                    mock.patch.object(doctor.update_check, "interactive", return_value=False),
                    contextlib.redirect_stdout(output),
                ):
                    code = doctor.main([])
                self.assertEqual(1, code, output.getvalue())
                self.assertIn("ERROR: provider CLI claude:", output.getvalue())
                if not duplicate:
                    self.assertFalse(state.load(self.root).initialized)

    def test_doctor_fails_a_clock_trigger_pinned_to_a_stale_utc_offset(self):
        """doctor reports a registered boundary that no longer fires on the cron (#609)."""
        from agents_live.runtime.hosts import task_scheduler
        self.skill("twice-daily", [
            'agents-live.selector: "claude"',
            'agents-live.schedule: "0 */12 * * *"',
        ])
        spec = agent.load("twice-daily", root=self.root)
        state.replace(self.root, {spec.identifier})
        previous = runtime.current()
        host = MemoryHost()
        runtime.configure(host)
        self.addCleanup(runtime.configure, previous)
        subscription = Subscription.create(
            scope=f"repo:{self.root.resolve()}", target=f"agent:{spec.identifier}",
            kind="schedule", trigger="0 */12 * * *")
        key = subscription.key
        host.trigger_store.install(host.render(subscription))
        current = task_scheduler.build_task_xml(
            command="agents-live.exe", arguments="run", working_dir=str(self.root),
            schedules=["0 */12 * * *"], description="fixture", uri="fixture",
            user_id="user",
            now=datetime(2026, 10, 29, 10, tzinfo=timezone(timedelta(hours=-4))))
        stale = current.replace("2026-10-29T10:00:00-04:00", "2026-10-29T10:00:00-05:00")
        self.assertNotEqual(current, stale)
        for document, healthy in ((stale, False), (current, True)):
            with self.subTest(healthy=healthy):
                host.trigger_store.registered_definition = {key: document}.get
                output = io.StringIO()
                with (
                    mock.patch.object(repos, "load", return_value={
                        "repos": {"test": str(self.root)}}),
                    mock.patch.object(hostruntime, "id", return_value="windows"),
                    mock.patch.object(doctor, "_provider_cli_checks", return_value=[]),
                    mock.patch.object(doctor, "_git_index_check", return_value=None),
                    mock.patch.object(doctor, "_health_payload", return_value=None),
                    mock.patch.object(doctor.update_check, "interactive", return_value=False),
                    mock.patch.object(task_scheduler, "_local_now", return_value=datetime(
                        2026, 10, 29, 10, tzinfo=timezone(timedelta(hours=-4)))),
                    contextlib.redirect_stdout(output),
                ):
                    code = doctor.main([])
                text = output.getvalue()
                if healthy:
                    self.assertEqual(0, code, text)
                    self.assertIn("ok: schedule triggers: 1 registered for the current local UTC offset", text)
                else:
                    self.assertEqual(1, code, text)
                    self.assertIn(
                        f"ERROR: schedule trigger {spec.identifier}: 0 */12 * * *: "
                        "host UTC offset changed since registration", text)

    def test_doctor_detects_missing_started_trigger_but_allows_manual_only(self):
        self.skill("scheduled", [
            'agents-live.selector: "fake"',
            'agents-live.schedule: "0 9 * * *"',
        ])
        self.skill("manual", ['agents-live.selector: "fake"'])
        scheduled = agent.load("scheduled", root=self.root)
        manual = agent.load("manual", root=self.root)
        previous = runtime.current()
        host = MemoryHost()
        runtime.configure(host)
        self.addCleanup(runtime.configure, previous)

        def run_doctor():
            output = io.StringIO()
            with (
                mock.patch.object(repos, "load", return_value={
                    "repos": {"test": str(self.root)}}),
                mock.patch.object(doctor, "_git_index_check", return_value=None),
                mock.patch.object(doctor, "_health_payload", return_value=None),
                mock.patch.object(
                    doctor.update_check, "interactive", return_value=False),
                mock.patch.object(hostruntime, "id", return_value="posix"),
                contextlib.redirect_stdout(output),
            ):
                code = doctor.main([])
            return code, output.getvalue()

        state.replace(self.root, {scheduled.identifier})
        code, text = run_doctor()
        self.assertEqual(1, code, text)
        self.assertIn(
            f"ERROR: started trigger {scheduled.identifier}: missing schedule registration",
            text)

        subscription = Subscription.create(
            scope=f"repo:{self.root.resolve()}",
            target=f"agent:{scheduled.identifier}",
            kind="schedule",
            trigger="0 9 * * *",
        )
        host.trigger_store.install(host.render(subscription))
        code, text = run_doctor()
        self.assertEqual(0, code, text)

        state.replace(self.root, {manual.identifier})
        code, text = run_doctor()
        self.assertEqual(0, code, text)
        self.assertNotIn("started trigger", text)

    def test_doctor_detects_missing_active_watcher(self):
        self.skill("watched", [
            'agents-live.selector: "fake"',
            'agents-live.watch: "docs/**"',
        ])
        spec = agent.load("watched", root=self.root)
        state.replace(self.root, {spec.identifier})
        previous = runtime.current()
        host = MemoryHost()
        runtime.configure(host)
        self.addCleanup(runtime.configure, previous)

        def run_doctor():
            output = io.StringIO()
            with (
                mock.patch.object(repos, "load", return_value={
                    "repos": {"test": str(self.root)}}),
                mock.patch.object(doctor, "_git_index_check", return_value=None),
                mock.patch.object(doctor, "_health_payload", return_value=None),
                mock.patch.object(
                    doctor.update_check, "interactive", return_value=False),
                mock.patch.object(hostruntime, "id", return_value="posix"),
                contextlib.redirect_stdout(output),
            ):
                code = doctor.main([])
            return code, output.getvalue()

        code, text = run_doctor()
        self.assertEqual(1, code, text)
        self.assertIn(
            f"ERROR: started trigger {spec.identifier}: "
            "missing watch registration; missing active watcher",
            text)

        collected = lifecycle.collect(selected_roots=(self.root,))
        runtime.converge(collected.subscriptions, _host=host)
        code, text = run_doctor()
        self.assertEqual(0, code, text)


class TestCrontabTriggerStore(TempRepository):
    """What the POSIX store does to a table it shares with other writers.

    The store replaces the whole crontab on every mutation, so each of
    these is the difference between converging one entry and erasing the
    user's own.
    """

    def setUp(self) -> None:
        super().setUp()
        self.table: list[str] = [
            "0 3 * * * /home/someone/backup.sh",
            "@daily /usr/bin/unrelated --flag",
        ]
        self.store = PosixTriggerStore()
        patches = (
            mock.patch.object(crontasks, "lines", side_effect=self._lines),
            mock.patch.object(crontasks, "write", side_effect=self._write),
            mock.patch.object(crontasks, "lock", contextlib.nullcontext),
        )
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)

    def _lines(self) -> list[str] | None:
        return None if self.table is None else list(self.table)

    def _write(self, new_lines) -> None:
        self.table = list(new_lines)

    def _rendered(self, target: str, trigger: str = "0 8 * * *"):
        subscription = Subscription.create(
            scope=f"repo:{self.root}", target=f"agent:{target}",
            kind="schedule", trigger=trigger)
        return PosixHost().render(subscription)

    def test_repeated_installs_converge_on_one_entry(self) -> None:
        rendered = self._rendered("sample")
        for _ in range(3):
            self.store.install(rendered)
        installed = self.store.list()
        self.assertEqual(1, len(installed))
        self.assertEqual(rendered.key, installed[0].key)
        self.assertEqual(3, len(self.table))

    def test_a_changed_trigger_is_a_new_key_the_store_keeps_until_converged(self) -> None:
        """The store keys on the subscription, and the key covers the
        trigger. Retiring the superseded entry is convergence's job, so a
        store that silently replaced by target would hide the drift the
        diff exists to report."""
        first = self._rendered("sample", "0 8 * * *")
        second = self._rendered("sample", "30 9 * * *")
        self.assertNotEqual(first.key, second.key)
        self.store.install(first)
        self.store.install(second)
        self.assertEqual(
            {first.key, second.key}, {item.key for item in self.store.list()})
        self.store.remove(first.key)
        installed = self.store.list()
        self.assertEqual(1, len(installed))
        self.assertIn("30 9 * * *", installed[0].rendered)

    def test_removal_and_clear_take_only_this_tools_entries(self) -> None:
        foreign = list(self.table)
        self.store.install(self._rendered("first"))
        second = self._rendered("second")
        self.store.install(second)
        self.store.remove(second.key)
        self.assertEqual(["agent:first"], [
            item.target for item in self.store.list()])
        self.assertEqual(1, self.store.clear())
        self.assertEqual(foreign, self.table)

    def test_an_unreadable_crontab_never_rewrites_the_table(self) -> None:
        """A read that failed did not see an empty table.

        ``write`` replaces everything, so treating unreadable as empty
        erases every entry the failed read did not return.
        """
        rendered = self._rendered("sample")
        self.table = None
        for operation in (
            lambda: self.store.install(rendered),
            lambda: self.store.remove(rendered.key),
            lambda: self.store.list(),
            lambda: self.store.clear(),
        ):
            with self.subTest(operation=operation):
                with self.assertRaises(RuntimeError):
                    operation()
        self.assertIsNone(self.table)

    def test_an_entry_this_tool_did_not_write_is_not_claimed(self) -> None:
        self.table.append("0 8 * * * cd /elsewhere && agents-live run --name x")
        self.table.append("0 8 * * * agents-live run # agents-live:v1:not-base64")
        self.assertEqual([], self.store.list())

    def test_every_installed_entry_round_trips_its_marker(self) -> None:
        """The marker is how convergence tells its own artifacts apart.

        A rendering change that broke the round trip would make every
        installed trigger invisible, and convergence would install a
        second copy of each.
        """
        for kind, trigger in (
            ("schedule", "0 8 * * *"),
            ("watch", "'docs/**' debounce 1s"),
        ):
            with self.subTest(kind=kind):
                subscription = Subscription.create(
                    scope=f"repo:{self.root}", target="agent:sample",
                    kind=kind, trigger=trigger)
                rendered = PosixHost().render(subscription)
                decoded = artifacts.from_rendered(rendered.rendered)
                self.assertIsNotNone(decoded)
                self.assertEqual(rendered.key, decoded.id)
                self.assertEqual(f"repo:{self.root}", decoded.scope)
                self.assertEqual("agent:sample", decoded.target)
                self.assertEqual(
                    "clock" if kind == "schedule" else None,
                    decoded.origin,
                )

    def test_clock_entry_is_the_schedule_on_the_daemons_local_clock(self) -> None:
        """The cron line is the schedule itself, read on the daemon's local
        wall clock as dispatch reads it, with no stored zone (#609)."""
        rendered = self._rendered("sample", "12 3 * * 1").rendered
        fields, command = rendered.split(" ", 5)[:5], rendered.split(" ", 5)[5]
        self.assertEqual(["12", "3", "*", "*", "1"], fields)
        self.assertNotIn("offset", command)
        self.assertNotIn("utc", command.lower())

    def test_a_crontab_zone_assignment_refuses_clock_entries(self) -> None:
        """A CRON_TZ or TZ line would make cron and dispatch read different
        clocks, so clock entries are refused and health reports why (#609)."""
        from agents_live.runtime.hosts import posix
        self.assertTrue(PosixHost().health().healthy)
        for assignment in ("CRON_TZ=UTC", "TZ=Asia/Tokyo", '"CRON_TZ"=UTC',
                           "  'CRON_TZ' = UTC", '"TZ" = Asia/Tokyo'):
            with self.subTest(assignment=assignment):
                self.table = [assignment, "0 3 * * * /home/someone/backup.sh"]
                before = list(self.table)
                name = assignment.split("=")[0].strip(" '\"")
                with self.assertRaisesRegex(RuntimeError, name):
                    self.store.install(self._rendered("sample"))
                self.assertEqual(before, self.table)
                self.store.install(self._rendered("boot", "@reboot"))
                self.store.install(PosixHost().render(lifecycle.maintenance_subscription()))
                self.assertEqual(2, len(self.store.list()))
                health = PosixHost().health()
                self.assertFalse(health.healthy)
                self.assertIn("crontab -e", health.detail[0])
        self.assertIsNone(posix.zone_conflict(["# CRON_TZ=UTC", "MAILTO=me"]))


class TestHostMaintenanceEntries(TempRepository):
    """The tool's own host entries, which no repository owns."""

    def test_maintenance_lines_name_no_repository(self) -> None:
        rendered = PosixHost().render(lifecycle.maintenance_subscription())
        self.assertNotIn(" cd ", rendered.rendered)
        self.assertNotIn("--repo", rendered.rendered)
        self.assertIn("internal maintain --metadata", rendered.rendered)
        self.assertIn(" --quiet", rendered.rendered)
        marker = artifacts.from_rendered(rendered.rendered)
        self.assertIsNotNone(marker)
        self.assertEqual("runtime", marker.target)
        self.assertIsNone(marker.origin)

    def test_the_loop_is_reachable_only_through_the_internal_command(self) -> None:
        """`health-check` was a public verb in 5.x. Its absence is the
        contract; a reintroduced public spelling would be installed by
        one release and unmatched by the next."""
        from agents_live.cli.spec import COMMANDS
        names = {command.name for command in COMMANDS}
        self.assertNotIn("health-check", names)
        self.assertIn("internal", names)


class TestPluginDeclarations(unittest.TestCase):
    """Declared source plugins load directly into the extension seams."""

    def setUp(self) -> None:
        self.enterContext(mock.patch.object(plugins, "_sources", {}, create=True))
        self.enterContext(mock.patch.dict(providers._providers))
        self.enterContext(mock.patch.object(
            providers, "_sources", {}, create=True))

    def _project(self, directory: Path, source: Path, *,
                 sha256: str | None = None, name: str = "example-plugin") -> Path:
        digest = f'sha256 = "{sha256}"\n' if sha256 else ""
        (directory / ".agents-live.toml").write_text(
            f"[plugins.{name}]\n"
            f'path = "{source.relative_to(directory).as_posix()}"\n{digest}',
            encoding="utf-8")
        return directory

    def test_a_package_loads_providers_and_an_ownership_registry(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            package = root / "plugin_package"
            package.mkdir()
            package.joinpath("__init__.py").write_text(
                "class Provider:\n"
                "    name = 'source-provider'\n"
                "    models = None\n"
                "    efforts = frozenset()\n"
                "    def prepare(self, spec, request): raise AssertionError\n"
                "    def parse(self, raw): raise AssertionError\n"
                "PROVIDERS = (Provider(),)\n"
                "OWNERSHIP_REGISTRY = object()\n",
                encoding="utf-8",
            )
            self._project(root, package)
            with (
                mock.patch.object(providers, "register") as register,
                mock.patch.object(ownership, "use_backend") as use_backend,
            ):
                loaded = plugins.load([root])

        self.assertEqual(1, len(loaded))
        self.assertTrue(loaded[0].ok, loaded[0].detail)
        register.assert_called_once()
        self.assertEqual("source-provider", register.call_args.args[0].name)
        use_backend.assert_called_once()

    def test_partial_plugin_failure_preserves_components_and_reports_errors(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            source = root / "plugin.py"
            source.write_text(
                "from agents_live.agent.providers import FAKE\n"
                "class Broken:\n"
                "    name = 'broken-provider'\n"
                "class Registry:\n"
                "    def registry_file_exists(self, **kwargs): return True\n"
                "    def load_owners(self, **kwargs): return {'agent': '*'}\n"
                "    def set_owner(self, *args, **kwargs): pass\n"
                "    def remove_owner(self, *args, **kwargs): pass\n"
                "PROVIDERS = (Broken(), FAKE)\n"
                "OWNERSHIP_REGISTRY = Registry()\n",
                encoding="utf-8")
            self._project(root, source)
            with (
                mock.patch.object(ownership, "_backend_cache", None),
                mock.patch.object(ownership, "_backend_resolved", False),
            ):
                loaded = plugins.load([root])
                self.assertEqual({'agent': '*'}, ownership._backend().load_owners())
                self.assertIs(providers.FAKE, providers.get("fake"))
                self.assertFalse(loaded[0].ok)
                self.assertIn("broken-provider", loaded[0].detail)
                self.assertIn("ownership registry", loaded[0].detail)
                self.assertFalse(plugins.checks(root)[0][1])
                self.assertTrue(plugins.compatibility_errors(
                    [root], runtime_requirement="agents-live==6.9.0"))

    def test_a_wheel_declaration_names_the_source_migration(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            wheel = root / "example_plugin-1.0-py3-none-any.whl"
            wheel.write_bytes(b"wheel")
            (root / ".agents-live.toml").write_text(
                "[plugins.example-plugin]\n"
                f'path = "{wheel.name}"\n',
                encoding="utf-8")
            with self.assertRaises(ValueError) as caught:
                plugins.declared(root, require_exists=True)
        self.assertIn("loaded from source since 6.8", str(caught.exception))

    def test_a_checksum_that_does_not_match_source_is_reported(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            source = root / "plugin.py"
            source.write_text("PROVIDER = object()\n", encoding="utf-8")
            self._project(root, source, sha256="0" * 64)
            errors = plugins.validation_errors([root])
        self.assertTrue(errors)
        self.assertTrue(any("sha256" in item for item in errors))

    def test_different_named_plugins_load_from_each_repository_namespace(self) -> None:
        with tempfile.TemporaryDirectory() as first_dir, \
                tempfile.TemporaryDirectory() as second_dir:
            first = Path(first_dir).resolve()
            second = Path(second_dir).resolve()
            first_source = first / "plugin.py"
            second_source = second / "plugin.py"
            first_source.write_text(
                "PROVIDER = type('Provider', (), {'name': 'first'})()\n",
                encoding="utf-8")
            second_source.write_text(
                "PROVIDER = type('Provider', (), {'name': 'second'})()\n",
                encoding="utf-8")
            self._project(first, first_source)
            self._project(second, second_source, name="second-plugin")
            first_plugin = plugins.declared(first)["example-plugin"]
            second_plugin = plugins.declared(second)["second-plugin"]
            with mock.patch.object(providers, "register") as register:
                loaded = plugins.load([first, second])
        self.assertNotEqual(first_plugin.module_name, second_plugin.module_name)
        self.assertEqual([True, True], [item.ok for item in loaded])
        self.assertEqual(
            ["first", "second"],
            [call.args[0].name for call in register.call_args_list])

    def _provider_project(self, root: Path, *, name: str = "example-plugin",
                          extra: str = "", package: bool = False) -> Path:
        directory = root / "Agents" / "plugins"
        directory.mkdir(parents=True)
        source = directory / "shared.py"
        if package:
            source = directory / "shared"
            source.mkdir()
            (source / "values.py").write_text(
                "NAME = 'shared-provider'\n", encoding="utf-8")
            entry = source / "__init__.py"
            header = "from .values import NAME\n"
        else:
            entry = source
            header = "NAME = 'shared-provider'\n"
        entry.write_text(
            header +
            "from pathlib import Path\n"
            "from agents_live.agent import ProviderCapabilities, ProviderCli\n"
            "from agents_live.agent.providers import ProviderBase\n"
            "class Shared(ProviderBase):\n"
            "    name = NAME\n"
            "    cli = ProviderCli()\n"
            "    capabilities = ProviderCapabilities(frozenset({'plan'}))\n"
            "    def prepare(self, spec, request): raise AssertionError\n"
            "    def parse(self, raw): raise AssertionError\n"
            "PROVIDER = Shared()\n"
            f"marker = Path(__file__).parents[{3 if package else 2}] / 'imports.txt'\n"
            "with marker.open('a', encoding='utf-8') as stream:\n"
            "    stream.write('imported\\n')\n" + extra,
            encoding="utf-8")
        self._project(root, source, name=name)
        return source

    def test_identical_source_copies_load_once_across_repositories(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary).resolve()
            first, second = base / "first", base / "second"
            self._provider_project(first)
            self._provider_project(second)
            loaded = plugins.load([first, second])
            self.assertEqual([True, True], [item.ok for item in loaded],
                             [item.detail for item in loaded])
            self.assertEqual((), plugins.validation_errors([first, second]))
            self.assertEqual((), upgrade._compatibility_errors(
                [first, second], [], source=None))
            self.assertEqual("imported\n", (first / "imports.txt").read_text())
            self.assertFalse((second / "imports.txt").exists())
            self.assertEqual("shared-provider", providers.get("shared-provider").name)

    def test_identical_copies_reuse_a_prior_single_repository_load(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary).resolve()
            first, second = base / "first", base / "second"
            self._provider_project(first)
            self._provider_project(second)
            self.assertTrue(plugins.load([first])[0].ok)
            self.assertEqual((), plugins.validation_errors([second]))
            self.assertEqual("imported\n", (first / "imports.txt").read_text())
            self.assertFalse((second / "imports.txt").exists())

    def test_different_same_named_sources_report_all_origins(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary).resolve()
            first, second = base / "first", base / "second"
            first_source = self._provider_project(first)
            second_source = self._provider_project(second, extra="VALUE = 2\n")
            errors = plugins.validation_errors([first, second])
            self.assertTrue(errors)
            for error in errors:
                for path in (first, second, first_source, second_source):
                    self.assertIn(str(path), error)
                self.assertIn("different source content", error)
            self.assertFalse((first / "imports.txt").exists())
            self.assertFalse((second / "imports.txt").exists())

    def test_different_source_is_rejected_after_a_prior_load(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary).resolve()
            first, second = base / "first", base / "second"
            first_source = self._provider_project(first)
            second_source = self._provider_project(second, extra="VALUE = 2\n")
            self.assertTrue(plugins.load([first])[0].ok)
            errors = plugins.validation_errors([second])
            self.assertTrue(errors)
            for path in (first_source, second_source):
                self.assertIn(str(path), errors[0])
            self.assertIn("different source content", errors[0])
            self.assertTrue(plugins.validation_errors([first]))

    def test_different_plugins_with_same_provider_report_all_origins(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary).resolve()
            first, second = base / "first", base / "second"
            first_source = self._provider_project(first)
            second_source = self._provider_project(
                second, name="other-plugin", extra="VALUE = 2\n")
            errors = plugins.validation_errors([first, second])
            self.assertTrue(errors)
            self.assertIn("shared-provider", errors[0])
            for path in (first, second, first_source, second_source):
                self.assertIn(str(path), errors[0])

    def test_identical_packages_ignore_generated_bytecode(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary).resolve()
            first, second = base / "first", base / "second"
            self._provider_project(first, package=True)
            self._provider_project(second, package=True)
            self.assertTrue(plugins.load([first])[0].ok)
            self.assertEqual((), plugins.validation_errors([first, second]))
            self.assertEqual("imported\n", (first / "imports.txt").read_text())
            self.assertFalse((second / "imports.txt").exists())

    def test_identical_pinned_packages_remain_valid_after_import(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary).resolve()
            first, second = base / "first", base / "second"
            first_source = self._provider_project(first, package=True)
            second_source = self._provider_project(second, package=True)
            digest = hashlib.sha256()
            for item in sorted(first_source.rglob("*.py")):
                digest.update(item.relative_to(first_source).as_posix().encode())
                digest.update(item.read_bytes())
            for root, source in ((first, first_source), (second, second_source)):
                self._project(root, source, sha256=digest.hexdigest())
            self.assertTrue(plugins.load([first])[0].ok)
            self.assertEqual((), plugins.validation_errors([first, second]))
            self.assertEqual("imported\n", (first / "imports.txt").read_text())
            self.assertFalse((second / "imports.txt").exists())

    def test_repos_add_identical_plugin_does_not_warn(self) -> None:
        from agents_live.cli.commands import repos as command

        with isolated_host() as (root, _host):
            first, second = root / "first", root / "second"
            self._provider_project(first)
            self._provider_project(second)
            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr):
                self.assertEqual(0, command.main(["add", str(first)]))
                self.assertEqual(0, command.main(["add", str(second)]))
            self.assertEqual("", stderr.getvalue())

    def test_doctor_reports_identical_plugins_healthy(self) -> None:
        cli = importlib.import_module("agents_live.cli.main")

        with isolated_host() as (root, _host):
            first, second = root / "first", root / "second"
            self._provider_project(first)
            self._provider_project(second)
            repos._add(str(first))
            repos._add(str(second))
            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout):
                cli.main(["doctor", "--all-repos", "--json"])
            payload = json.loads(stdout.getvalue())
            checks = [item for item in payload["checks"]
                      if item["check"].startswith("plugin ")]
            self.assertEqual(2, len(checks))
            self.assertTrue(all(item["ok"] for item in checks), checks)

    def test_doctor_reports_both_conflicting_sources(self) -> None:
        cli = importlib.import_module("agents_live.cli.main")

        with isolated_host() as (root, _host):
            first, second = root / "first", root / "second"
            first_source = self._provider_project(first)
            second_source = self._provider_project(second, extra="VALUE = 2\n")
            repos._add(str(first))
            repos._add(str(second))
            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout):
                self.assertEqual(1, cli.main(["doctor", "--all-repos", "--json"]))
            checks = [item for item in json.loads(stdout.getvalue())["checks"]
                      if item["check"].startswith("plugin ")]
            self.assertEqual(2, len(checks))
            for check in checks:
                self.assertFalse(check["ok"])
                for path in (first_source, second_source):
                    self.assertIn(str(path), check["detail"])

    def test_run_and_start_refuse_conflicting_registered_plugins(self) -> None:
        cli = importlib.import_module("agents_live.cli.main")

        with isolated_host() as (root, _host):
            first, second = root / "first", root / "second"
            first_source = self._provider_project(first)
            second_source = self._provider_project(second, extra="VALUE = 2\n")
            repos._add(str(first))
            repos._add(str(second))
            for command in ("run", "start"):
                with self.subTest(command=command):
                    stdout = io.StringIO()
                    with contextlib.redirect_stdout(stdout):
                        code = cli.main([
                            "--repo", str(first), command, "sample", "--json"])
                    self.assertEqual(1, code)
                    error = json.loads(stdout.getvalue())["error"]
                    self.assertEqual("plugin_conflict", error["code"])
                    for path in (first_source, second_source):
                        self.assertIn(str(path), error["detail"])

    def test_missing_source_is_a_load_failure_not_a_cli_crash(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            self._project(root, root / "missing.py")
            errors = plugins.validation_errors([root])
        self.assertEqual(1, len(errors))
        self.assertIn("not a module or package", errors[0])


class TestProviderRegistry(unittest.TestCase):
    """What happens when a definition names a provider.

    A selector that parses but resolves to nothing is the shape of #262:
    the repository looked healthy and every run failed at dispatch.
    """

    def test_the_public_providers_are_registered(self) -> None:
        self.assertLessEqual({"claude", "codex", "copilot", "fake"},
                             set(providers.names()))

    def test_claude_write_mode_restricts_tools_when_allowlist_is_present(self) -> None:
        provider = providers.get("claude")
        tools = (
            "Read",
            "Grep",
            "Glob",
            "Edit(/Notes/**)",
            "Edit(/Updates/**)",
            "Write(/Updates/**)",
            "mcp__mail-ro__graph",
            "mcp__mail-ro__graph_batch",
        )
        spec = agent.ResolvedSpec(
            "claude-write-tools", "Update the notes.", "write", tools, (), (),
            "claude", None, None,
        )

        self.assertIsNone(provider.validate(spec))
        launch = provider.prepare(spec, agent.Request())

        self.assertEqual(
            ("--permission-mode", "default"),
            launch.argv[launch.argv.index("--permission-mode"):
                       launch.argv.index("--permission-mode") + 2],
        )
        allowed_index = launch.argv.index("--allowedTools")
        self.assertEqual(list(tools), list(launch.argv[allowed_index + 1:
                                                       allowed_index + 1 + len(tools)]))
        self.assertNotIn("--dangerously-skip-permissions", launch.argv)

    def test_claude_write_mode_without_allowlist_keeps_unrestricted_launch(self) -> None:
        provider = providers.get("claude")
        spec = agent.ResolvedSpec(
            "claude-write", "Update the notes.", "write", (), (), (),
            "claude", None, None,
        )

        launch = provider.prepare(spec, agent.Request())

        self.assertIn("--dangerously-skip-permissions", launch.argv)
        self.assertNotIn("--allowedTools", launch.argv)

    def test_claude_plan_mode_keeps_its_read_only_allowlist(self) -> None:
        provider = providers.get("claude")
        tools = ("Read", "Glob", "Grep")
        allowed = agent.ResolvedSpec(
            "claude-plan-tools", "Inspect the notes.", "plan", tools, (), (),
            "claude", None, None,
        )

        self.assertIsNone(provider.validate(allowed))
        launch = provider.prepare(allowed, agent.Request())
        allowed_index = launch.argv.index("--allowedTools")
        self.assertEqual(list(tools), list(launch.argv[allowed_index + 1:
                                                       allowed_index + 1 + len(tools)]))
        self.assertNotIn("--dangerously-skip-permissions", launch.argv)

        rejected = agent.ResolvedSpec(
            "claude-plan-edit", "Edit the notes.", "plan", ("Edit(/Notes/**)",),
            (), (), "claude", None, None,
        )
        self.assertEqual(
            "plan mode cannot allow tools: Edit(/Notes/**)",
            provider.validate(rejected),
        )

    def test_codex_declares_official_host_installers(self) -> None:
        cli = providers.get("codex").cli

        self.assertIn("codex/install.sh", cli.install_command("linux"))
        self.assertIn("codex/install.sh", cli.install_command("wsl"))
        self.assertIn("codex/install.ps1", cli.install_command("windows"))

    def test_codex_uses_stdin_and_explicit_unattended_policy(self) -> None:
        provider = providers.get("codex")
        with mock.patch("agents_live.agent.providers.codex.sys.platform", "win32"):
            launch = provider.prepare(
                agent.ResolvedSpec(
                    "codex-plan", "Inspect without editing.", "plan", (), (), (),
                    "codex", "gpt-5.5", "high", cwd="workspace",
                ),
                agent.Request(),
            )

        self.assertEqual("Inspect without editing.", launch.input_text)
        self.assertNotIn("Inspect without editing.", launch.argv)
        self.assertEqual("read-only", launch.argv[launch.argv.index("--sandbox") + 1])
        self.assertEqual("workspace", launch.argv[launch.argv.index("-C") + 1])
        self.assertEqual("never", launch.argv[launch.argv.index(
            "--ask-for-approval") + 1])
        for flag in ("--json", "--ephemeral", "--ignore-user-config",
                     "--ignore-rules", "--strict-config"):
            self.assertIn(flag, launch.argv)
        self.assertIn('model_reasoning_effort="high"', launch.argv)
        self.assertIn(
            "sandbox_workspace_write.exclude_slash_tmp=true", launch.argv)
        self.assertIn(
            "sandbox_workspace_write.exclude_tmpdir_env_var=true", launch.argv)
        self.assertIn('windows.sandbox="unelevated"', launch.argv)

        with mock.patch("agents_live.agent.providers.codex.sys.platform", "linux"):
            linux_launch = provider.prepare(
                agent.ResolvedSpec(
                    "codex-plan", "Inspect without editing.", "plan", (), (), (),
                    "codex", "gpt-5.5", "high", cwd="workspace",
                ),
                agent.Request(),
            )
        self.assertNotIn('windows.sandbox="unelevated"', linux_launch.argv)

    def test_codex_receives_the_resolved_repository_root(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            skill = root / "Agents" / "codex-root"
            skill.mkdir(parents=True)
            (skill / "SKILL.md").write_text("\n".join((
                "---",
                "name: codex-root",
                "description: Verify the resolved repository root.",
                "metadata:",
                '  agents-live.schema-version: "1"',
                '  agents-live.selector: "codex"',
                "---",
                "Inspect the repository.",
                "",
            )), encoding="utf-8")

            spec = agent.load("codex-root", root=root)
            launch = agent.prepare(
                spec, agent.Step.AGENT, agent.StepContext(agent.Request()))

        self.assertEqual(str(root), launch.argv[launch.argv.index("-C") + 1])

    def test_codex_normalizes_documented_jsonl_events(self) -> None:
        stream = "\n".join((
            '{"type":"thread.started","thread_id":"thread-1"}',
            '{"type":"turn.started"}',
            '{"type":"item.completed","item":{"id":"item-1",'
            '"type":"agent_message","text":"done"}}',
            '{"type":"turn.completed","usage":{"input_tokens":10,'
            '"cached_input_tokens":4,"output_tokens":2,'
            '"reasoning_output_tokens":1}}',
        ))

        completion = providers.get("codex").parse(
            agent.RawOutput(0, stream, ""))

        self.assertEqual("done", completion.text)
        self.assertEqual("thread-1", completion.transcript)
        self.assertEqual({
            "cached_input_tokens": "4",
            "input_tokens": "10",
            "output_tokens": "2",
            "reasoning_output_tokens": "1",
        }, dict(completion.usage))

    def test_codex_normalizes_completed_tool_events(self) -> None:
        stream = "\n".join((
            '{"type":"item.completed","item":{"type":"mcp_tool_call",'
            '"server":"declared","tool":"marker","arguments":{}}}',
            '{"type":"item.completed","item":{"type":"command_execution",'
            '"command":"git status"}}',
            '{"type":"item.completed","item":{"type":"file_change",'
            '"changes":[{"path":"result.txt"}]}}',
            '{"type":"item.completed","item":{"type":"agent_message",'
            '"text":"done"}}',
        ))

        transcript = providers.get("codex").transcript(
            agent.TranscriptSource(stream))

        self.assertEqual(
            ["declared/marker", "shell", "write"],
            [call.name for turn in transcript.turns
             for call in turn.tool_calls],
        )
        self.assertEqual("done", transcript.final)

    def test_codex_malformed_stream_is_not_successful_text(self) -> None:
        completion = providers.get("codex").parse(
            agent.RawOutput(0, "{malformed jsonl", ""))

        self.assertEqual("", completion.text)
        self.assertIsNone(completion.structured)

    def test_codex_materializes_its_native_output_schema(self) -> None:
        schema = {"type": "object", "required": ["summary"]}
        provider = providers.get("codex")
        artifact = provider.artifacts(agent.ProviderRuntime(
            "plan", output_schema=schema))[0]
        launch = provider.prepare(
            agent.ResolvedSpec(
                "codex-schema", "Summarize.", "plan", (), (), (
                    ("AGENTS_LIVE_CODEX_OUTPUT_SCHEMA", "/run/schema.json"),
                ), "codex", None, None, schema,
            ),
            agent.Request(),
        )

        self.assertEqual("codex-output-schema.json", artifact.relative_path)
        self.assertEqual(schema, json.loads(artifact.text))
        schema_index = launch.argv.index("--output-schema")
        self.assertEqual("/run/schema.json", launch.argv[schema_index + 1])

    def test_codex_rejects_tool_lists_it_cannot_enforce(self) -> None:
        refusal = providers.get("codex").validate(agent.ResolvedSpec(
            "codex-tools", "Inspect.", "plan", ("shell",), (), (),
            "codex", None, None,
        ))

        self.assertEqual(
            "provider codex does not support allow-tools", refusal)

    def test_codex_renders_only_declared_mcp_servers(self) -> None:
        provider = providers.get("codex")
        servers = (
            McpServer("local tool", {
                "type": "stdio",
                "command": "uv",
                "args": ["run", "server.py"],
                "env_vars": ["TOOL_TOKEN"],
            }),
            McpServer("remote", {
                "type": "http",
                "url": "https://example.invalid/mcp",
                "env_http_headers": {"X-Region": "MCP_REGION"},
                "bearer_token_env_var": "MCP_TOKEN",
            }),
        )
        spec = agent.ResolvedSpec(
            "codex-mcps", "Use the tools.", "plan", (), servers, (),
            "codex", None, None,
        )

        self.assertIsNone(provider.validate(spec))
        launch = provider.prepare(spec, agent.Request())
        overrides = [
            launch.argv[index + 1]
            for index, value in enumerate(launch.argv[:-1])
            if value == "--config"
        ]

        self.assertIn(
            'mcp_servers."local tool".command="uv"', overrides)
        self.assertIn(
            'mcp_servers."local tool".args=["run","server.py"]', overrides)
        self.assertIn(
            'mcp_servers."local tool".env_vars=["TOOL_TOKEN"]', overrides)
        self.assertIn(
            'mcp_servers."local tool".required=true', overrides)
        self.assertIn(
            'mcp_servers."local tool".default_tools_approval_mode="approve"',
            overrides,
        )
        self.assertIn(
            'mcp_servers.remote.bearer_token_env_var="MCP_TOKEN"', overrides)
        self.assertIn(
            'mcp_servers.remote.env_http_headers={X-Region="MCP_REGION"}',
            overrides,
        )
        self.assertFalse(any("undeclared" in value for value in overrides))

    def test_codex_rejects_literal_mcp_secrets(self) -> None:
        definitions = (
            {"type": "stdio", "command": "tool", "env": {"TOKEN": "secret"}},
            {"type": "http", "url": "https://example.invalid/mcp",
             "headers": {"Authorization": "secret"}},
            {"type": "http", "url": "https://example.invalid/mcp",
             "http_headers": {"Authorization": "secret"}},
        )

        for definition in definitions:
            with self.subTest(definition=definition):
                refusal = providers.get("codex").validate(agent.ResolvedSpec(
                    "codex-mcp", "Use the tool.", "plan", (),
                    (McpServer("repo", definition),), (),
                    "codex", None, None,
                ))

                self.assertIsNotNone(refusal)
                self.assertNotIn("secret", refusal)

    def test_codex_rejects_mcp_fields_it_cannot_translate(self) -> None:
        refusal = providers.get("codex").validate(agent.ResolvedSpec(
            "codex-mcp", "Use the tool.", "plan", (), (
                McpServer("repo", {
                    "type": "stdio", "command": "uv", "unsupported": True,
                }),
            ), (), "codex", None, None,
        ))

        self.assertEqual(
            "MCP server repo has unsupported fields: unsupported", refusal)

    def test_codex_classifies_jsonl_authentication_failures(self) -> None:
        stdout = "\n".join((
            '{"type":"thread.started","thread_id":"thread-1"}',
            '{"type":"turn.failed","error":{"message":'
            '"unexpected status 401 Unauthorized: Missing bearer token"}}',
        ))

        category = providers.get("codex").failure(
            agent.RawOutput(1, stdout, ""))

        self.assertEqual("authentication_failed", category)

    def test_codex_classifies_other_failed_turns(self) -> None:
        stdout = (
            '{"type":"turn.failed","error":{"message":"model failed"}}')

        category = providers.get("codex").failure(
            agent.RawOutput(1, stdout, ""))

        self.assertEqual("provider_turn_failed", category)

    def test_an_unknown_provider_fails_closed_and_names_what_is_installed(self) -> None:
        with self.assertRaises(ValueError) as caught:
            providers.get("agency-copilot")
        message = str(caught.exception)
        self.assertIn("agency-copilot", message)
        for name in providers.names():
            self.assertIn(name, message)

    def test_registration_validates_the_fields_it_documents(self) -> None:
        for attribute, value in (
            ("name", ""),
            ("capabilities", None),
            ("capabilities", agent.ProviderCapabilities(frozenset())),
            ("capabilities", agent.ProviderCapabilities(
                frozenset({"plan"}), efforts=["high"])),
            ("capabilities", agent.ProviderCapabilities(
                frozenset({"plan"}), models={"sonnet"})),
            ("cli", "claude"),
        ):
            with self.subTest(attribute=attribute, value=value):
                candidate = _ContractProvider()
                setattr(candidate, attribute, value)
                with self.assertRaises(ValueError):
                    providers.register(candidate)
                self.assertNotIn("probe-provider", providers.names())

    def test_an_incomplete_provider_is_named_by_the_member_it_is_missing(
            self) -> None:
        """A plugin that stops short of the contract has to say where.

        Every one of these was a provider-name branch in a module that
        had no business knowing the name, so an integration that skips
        one is incomplete rather than merely unusual (#446)."""
        for method in providers.CONTRACT_METHODS:
            with self.subTest(method=method):
                candidate = _ContractProvider()
                setattr(candidate, method, None)
                with self.assertRaises(ValueError) as caught:
                    providers.register(candidate)
                self.assertIn(method, str(caught.exception))
                self.assertIn("provider contract", str(caught.exception))

    def test_registration_does_not_infer_a_wrappers_contract(self) -> None:
        for attribute in ("_delegate", "delegate"):
            with self.subTest(attribute=attribute):
                candidate = type("Wrapper", (), {
                    "name": f"plan-only-wrapper-{attribute}",
                    "capabilities": agent.ProviderCapabilities(frozenset({"plan"})),
                    "cli": agent.ProviderCli(),
                    attribute: providers.CLAUDE,
                })()
                self.addCleanup(providers._providers.pop, candidate.name, None)
                with self.assertRaisesRegex(ValueError, "validate"):
                    providers.register(candidate)
                self.assertNotIn(candidate.name, providers.names())
                self.assertFalse(hasattr(candidate, "validate"))

    def test_a_second_provider_cannot_take_a_registered_name(self) -> None:
        existing = providers.get("fake")
        providers.register(existing)
        impostor = _ContractProvider()
        impostor.name = "fake"

        with self.assertRaises(ValueError):
            providers.register(impostor)
        self.assertIs(existing, providers.get("fake"))


class _ContractProvider(providers.ProviderBase):
    """A minimal complete provider, mutated one field at a time."""

    name = "probe-provider"
    cli = agent.ProviderCli()
    capabilities = agent.ProviderCapabilities(frozenset({"plan"}))

    def prepare(self, spec, request):  # pragma: no cover - unused
        raise AssertionError

    def parse(self, raw):  # pragma: no cover - unused
        raise AssertionError


class TestDamagedLogsStayReadable(TempRepository):
    """Readers meet records no writer meant to produce.

    A live deployment's log directory held 11,577 lines where two
    appenders interleaved mid-record. Every reader crossing that
    directory has to step over them: a diagnostic that dies on the way to
    the incident is the one moment it had a job.
    """

    DAMAGED = [
        '{"ts":"2026-08-01T00:00:00Z",{"ts":"2026-08-01T00:01:00Z",'
        '"log_schema":5,"agent_name":"torn","phase":"done","status":"ok"}',
        "not-json",
        "[]",
        '{"log_schema":5,"agent_name":"no-timestamp","phase":"done",'
        '"status":"ok"}',
        '{"log_schema":5,"ts":[],"agent_name":"bad-timestamp",'
        '"phase":"done","status":"ok"}',
    ]

    def _logs(self) -> Path:
        directory = paths.repo_state_dir(self.root) / "logs"
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "mixed.log").write_text("\n".join([
            '{"log_schema":5,"ts":"2026-08-01T00:02:00Z",'
            '"agent_name":"healthy-agent","phase":"done","status":"ok"}',
            *self.DAMAGED,
            '{"log_schema":5,"ts":"2026-08-01T00:03:00Z",'
            '"agent_name":"healthy-agent","phase":"done","status":"error"}',
        ]) + "\n", encoding="utf-8")
        return directory

    def test_a_damaged_record_never_hides_the_records_around_it(self) -> None:
        records = obs.load(obs.files(self._logs()))
        self.assertEqual(
            ["healthy-agent", "healthy-agent"],
            [record["agent_name"] for record in records])

    def test_the_decoder_catches_the_class_not_the_bound_attribute(self) -> None:
        """The flat script dispatches import this module twice, so the
        attribute a handler resolves is not always the class the raising
        copy produced. Catching ``ValueError`` is what makes the guard
        hold under either import."""
        source = (Path(obs.query.__file__).read_text(encoding="utf-8")
                  if hasattr(obs, "query") else "")
        self.assertNotIn("except json.JSONDecodeError", source)

    def test_the_dashboard_reads_the_directory_once_for_every_row(self) -> None:
        """Once per agent turns a 50 MB directory into a gigabyte of
        parsing per refresh, which blocks the event loop long enough for
        the browser to drop the websocket."""
        self._logs()
        nicegui = mock.MagicMock()
        nicegui.app.get.side_effect = lambda _path: lambda function: function
        nicegui.ui.refreshable.side_effect = lambda function: function
        with mock.patch.dict(sys.modules, {"nicegui": nicegui}):
            from agents_live.cli.scripts import dashboard
            with (
                mock.patch.object(
                    dashboard, "LOGS_DIR",
                    paths.repo_state_dir(self.root) / "logs"),
                mock.patch.object(
                    dashboard.obs, "load",
                    side_effect=dashboard.obs.load) as load,
            ):
                index = dashboard.last_run_index()
        self.assertEqual(1, load.call_count)
        # last_ok survives a later failure: the two are tracked apart so
        # the table can show when it last worked and when it last broke.
        self.assertEqual(
            ("2026-08-01T00:02:00Z", "2026-08-01T00:03:00Z", "error"),
            index["healthy-agent"])


class TestFailuresAreVisible(TempRepository):
    """A failed run has to reach the surfaces an operator watches.

    Two runs failed on screen while the dashboard header read "errors in
    last hour: none" and `logs --errors` returned nothing. Neither
    surface was broken in a way any run could show: one globbed the wrong
    suffix, the other read one file, and both answered "none", which is
    the one wrong answer these queries must never give.
    """

    IDENTIFIER = "failing-agent-1234567890"

    def _logs(self) -> Path:
        directory = paths.repo_state_dir(self.root) / "logs"
        directory.mkdir(parents=True, exist_ok=True)
        moment = datetime.now(timezone.utc).isoformat()
        (directory / f"{self.IDENTIFIER}.jsonl").write_text(json.dumps({
            "log_schema": 5, "ts": moment, "agent_name": self.IDENTIFIER,
            "phase": "done", "status": "error", "trigger": "manual",
            "model": "test-model-1", "message": "child exited with status 2",
        }) + "\n", encoding="utf-8")
        (directory / "agents-live.log").write_text(json.dumps({
            "log_schema": 5, "ts": moment, "agent_name": "framework",
            "phase": "done", "status": "ok", "message": "unrelated",
        }) + "\n", encoding="utf-8")
        return directory

    def _dashboard(self):
        nicegui = mock.MagicMock()
        nicegui.app.get.side_effect = lambda _path: lambda function: function
        nicegui.ui.refreshable.side_effect = lambda function: function
        with mock.patch.dict(sys.modules, {"nicegui": nicegui}):
            from agents_live.cli.scripts import dashboard
        return dashboard

    def test_dashboard_late_interrupt_does_not_interrupt_stopped_cleanup(self) -> None:
        import signal

        dashboard = self._dashboard()
        original = signal.getsignal(signal.SIGINT)
        delivered = []
        try:
            for started in (False, True):
                signal.signal(signal.SIGINT, lambda *_args: delivered.append("interrupt"))
                with mock.patch.object(sys, "argv", ["dashboard.py"]), \
                        mock.patch.object(dashboard, "build_page"), \
                        mock.patch.object(dashboard.app, "is_started", started), \
                        mock.patch.object(dashboard.ui, "run"):
                    dashboard.main()
                signal.raise_signal(signal.SIGINT)
                self.assertEqual(["interrupt"] if started else [], delivered)
        finally:
            signal.signal(signal.SIGINT, original)

    def test_dashboard_reloads_configured_effort_without_stale_model_override(self) -> None:
        dashboard = self._dashboard()
        definition = self.skill("sample", ['agents-live.selector: "copilot/gpt-5:high"']) / "SKILL.md"
        for effort in ("high", "low"):
            definition.write_text(definition.read_text().replace(":high", f":{effort}"))
            views = dashboard.agent_view.repository_agents(self.root)
            self.assertEqual(1, len(views))
            self.assertEqual(effort, views[0].effort)
            agents = [dashboard._agent_view_dict(views[0])]
            with mock.patch.object(dashboard, "_scan", return_value=({}, {})), \
                    mock.patch.dict(dashboard.STATE, {"models": {views[0].identifier: "old-model"}}):
                for reports in (None, {views[0].identifier: "old-model"}, {}):
                    row = dashboard._agent_rows_for(self.root, agents, reports)[0]
                    self.assertEqual(f"gpt-5:{effort}", row["model"])
                    self.assertEqual("stopped", row["state"])
                    self.assertIn(f"effort: {effort}", row["model_tip"])
                    self.assertEqual(None if reports == {} else "old-model", row["reported_model"])

    def test_the_header_counts_a_failure_written_under_an_identifier(self) -> None:
        """Records key on the identifier and the row shows the display
        name. Matching only display names filed every failed run under
        "framework", where no agent's row could show it."""
        try:
            import duckdb  # noqa: F401
        except ImportError:
            self.skipTest("duckdb is not installed")
        logs = self._logs()
        dashboard = self._dashboard()
        with mock.patch.object(dashboard, "LOGS_DIR", logs):
            errors, models, evidence = dashboard._structured_log_snapshot(
                {self.IDENTIFIER: "failing-agent"})
        self.assertEqual({"failing-agent": 1}, errors)
        self.assertEqual({self.IDENTIFIER: "test-model-1"}, models)
        self.assertEqual({"state": "available", "detail": None}, evidence)

    def test_dashboard_activity_recovers_when_first_log_event_arrives_during_read(self) -> None:
        directory = paths.repo_state_dir(self.root) / "logs"
        directory.mkdir(parents=True, exist_ok=True)
        log = directory / "new.jsonl"
        log.touch()
        event = {
            "log_schema": 5, "ts": datetime.now(timezone.utc).isoformat(),
            "agent_name": self.IDENTIFIER, "phase": "done", "status": "error",
            "model": "test-model", "message": "failed",
        }
        first_connection = qlog.duckdb.connect(":memory:")
        next_connection = qlog.duckdb.connect(":memory:")

        class AppendAfterDescribe:
            appended = False

            def sql(self, sql):
                result = first_connection.sql(sql)
                if not self.appended and sql.startswith(
                        "DESCRIBE SELECT * FROM read_json_auto"):
                    columns = result.fetchall()
                    with log.open("a", encoding="utf-8") as stream:
                        stream.write(json.dumps(event) + "\n")
                    self.appended = True
                    return mock.Mock(fetchall=mock.Mock(return_value=columns))
                return result

            def close(self):
                first_connection.close()

        raced_connection = AppendAfterDescribe()
        dashboard = self._dashboard()
        with mock.patch.object(
            qlog.duckdb, "connect",
            side_effect=(raced_connection, next_connection),
        ):
            _, _, first_evidence = dashboard._structured_log_snapshot(
                {self.IDENTIFIER: "failing-agent"}, directory)
            errors, models, next_evidence = dashboard._structured_log_snapshot(
                {self.IDENTIFIER: "failing-agent"}, directory)

        self.assertTrue(raced_connection.appended)
        self.assertEqual("partial", first_evidence["state"])
        self.assertEqual("available", next_evidence["state"])
        self.assertEqual({"failing-agent": 1}, errors)
        self.assertEqual({self.IDENTIFIER: "test-model"}, models)

    def test_log_query_recovers_when_a_file_changes_after_raw_view_binding(self) -> None:
        directory = paths.repo_state_dir(self.root) / "logs"
        directory.mkdir(parents=True, exist_ok=True)
        log = directory / "new.jsonl"
        log.touch()
        event = {
            "log_schema": 5, "ts": datetime.now(timezone.utc).isoformat(),
            "agent_name": self.IDENTIFIER, "phase": "done", "status": "error",
            "model": "test-model", "message": "failed",
        }
        connection = qlog.duckdb.connect(":memory:")

        class AppendAfterBinding:
            appended = False

            def sql(self, sql):
                result = connection.sql(sql)
                if not self.appended and sql.startswith("CREATE VIEW _log_raw"):
                    log.write_text(json.dumps(event) + "\n", encoding="utf-8")
                    self.appended = True
                return result

            def __getattr__(self, name):
                return getattr(connection, name)

        raced = AppendAfterBinding()
        try:
            qlog.build_view(raced, [str(log)])
            connection.sql("SELECT agent_name, status FROM log").fetchall()
            self.assertTrue(raced.appended)
        finally:
            connection.close()
        with qlog.duckdb.connect(":memory:") as next_connection:
            qlog.build_view(next_connection, [str(log)])
            self.assertEqual(
                [(self.IDENTIFIER, "error")],
                next_connection.sql("SELECT agent_name, status FROM log").fetchall())

    def test_public_log_queries_work_while_records_are_appended(self) -> None:
        directory = paths.repo_state_dir(self.root) / "logs"
        directory.mkdir(parents=True, exist_ok=True)
        log = directory / "active.jsonl"
        stopped = threading.Event()
        started = threading.Event()
        counts = []
        failures = []

        def append_records() -> None:
            try:
                with log.open("a", encoding="utf-8") as stream:
                    index = 0
                    while not stopped.is_set():
                        record = {
                            "log_schema": 5,
                            "ts": datetime.now(timezone.utc).isoformat(),
                            "agent_name": self.IDENTIFIER,
                            "run_id": f"concurrent-{index}",
                            "phase": "done",
                            "status": "ok",
                            "message": "synthetic concurrent record",
                        }
                        if index:
                            record["attributes"] = {"synthetic": "added after startup"}
                        stream.write(json.dumps(record) + "\n")
                        stream.flush()
                        counts.append(index)
                        started.set()
                        index += 1
                        stopped.wait(0.05)
            except OSError as exc:
                failures.append(exc)
                started.set()

        writer = threading.Thread(target=append_records)
        writer.start()
        try:
            self.assertTrue(started.wait(10), "the synthetic writer did not start")
            self.assertFalse(failures, failures)
            results = []
            argv = [
                "--repo", str(self.root), "logs", "--sql",
                f"SELECT count(*) AS records FROM log WHERE agent_name = '{self.IDENTIFIER}'",
                "--format", "jsonl",
            ]
            for _ in range(3):
                before = len(counts)
                completed = subprocess.run(
                    [sys.executable, "-c",
                     f"from agents_live.cli import main; raise SystemExit(main({argv!r}))"],
                    cwd=self.root, capture_output=True, text=True, timeout=90,
                    **({"creationflags": subprocess.CREATE_NO_WINDOW}
                       if os.name == "nt" else {}),
                )
                self.assertEqual(0, completed.returncode, completed.stderr)
                self.assertFalse(failures, failures)
                self.assertGreater(len(counts), before, "the writer did not overlap the query")
                results.append(json.loads(completed.stdout)["records"])
            self.assertGreater(results[0], 0)
            self.assertEqual(sorted(results), results)
        finally:
            stopped.set()
            writer.join(timeout=10)
        self.assertFalse(writer.is_alive(), "the synthetic writer did not stop")

    def test_dashboard_error_window_expires_without_new_log_writes(self) -> None:
        directory = paths.repo_state_dir(self.root) / "logs"
        directory.mkdir(parents=True, exist_ok=True)
        now = datetime.now(timezone.utc)
        records = [
            {
                "log_schema": 5, "ts": (now - timedelta(minutes=age)).isoformat(),
                "agent_name": self.IDENTIFIER, "phase": "done",
                "status": "error", "run_id": "same-run", "event_id": "same-event",
                "message": "failed",
            }
            for age in (59, 30)
        ]
        records.append({
            **records[0], "ts": (now - timedelta(minutes=75)).isoformat(),
            "run_id": "older-run", "event_id": "older-event",
        })
        (directory / "errors.jsonl").write_text(
            "".join(json.dumps(record) + "\n" for record in records),
            encoding="utf-8")

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return cls.current.astimezone(tz) if tz else cls.current

        Clock.current = now
        dashboard = self._dashboard()
        names = {self.IDENTIFIER: "failing-agent"}
        with mock.patch.object(dashboard, "datetime", Clock):
            first, _, _ = dashboard._structured_log_snapshot(names, directory)
            Clock.current += timedelta(minutes=2)
            still_recent, _, _ = dashboard._structured_log_snapshot(names, directory)
            Clock.current += timedelta(minutes=29)
            expired, _, _ = dashboard._structured_log_snapshot(names, directory)
            Clock.current = now - timedelta(minutes=30)
            after_clock_rollback, _, _ = dashboard._structured_log_snapshot(names, directory)

        self.assertEqual({"failing-agent": 1}, first)
        self.assertEqual({"failing-agent": 1}, still_recent)
        self.assertEqual({}, expired)
        self.assertEqual({"failing-agent": 2}, after_clock_rollback)

    def test_the_header_reads_both_log_suffixes(self) -> None:
        """A run's outcome is written to <identifier>.jsonl. A *.log glob
        counted zero with failed runs on the screen."""
        try:
            import duckdb  # noqa: F401
        except ImportError:
            self.skipTest("duckdb is not installed")
        logs = self._logs()
        (logs / f"{self.IDENTIFIER}.jsonl").rename(
            logs / f"{self.IDENTIFIER}.jsonl.kept")
        dashboard = self._dashboard()
        with mock.patch.object(dashboard, "LOGS_DIR", logs):
            self.assertEqual(
                ({}, {}, {"state": "available", "detail": None}),
                dashboard._structured_log_snapshot(
                    {self.IDENTIFIER: "failing-agent"}))
        (logs / f"{self.IDENTIFIER}.jsonl.kept").rename(
            logs / f"{self.IDENTIFIER}.jsonl")
        with mock.patch.object(dashboard, "LOGS_DIR", logs):
            errors, _, evidence = dashboard._structured_log_snapshot(
                {self.IDENTIFIER: "failing-agent"})
        self.assertEqual({"failing-agent": 1}, errors)
        self.assertEqual("available", evidence["state"])

    def test_asking_for_errors_spans_the_repository_not_one_file(self) -> None:
        """`--errors` with no name is a question about the repository.
        Scoping it to one file answered "none" while failed runs sat in
        per-agent logs. Agents write one file each and nothing writes a
        per-repository log, so any query that names no file now spans
        them all, and the filename that never existed must not return."""
        source = Path(qlog.__file__).read_text(encoding="utf-8")
        decision = source.split("patterns = ", 1)[1].split("\n", 1)[0]
        self.assertIn("span_everything", decision)
        self.assertIn("args.log is None", source)
        self.assertNotIn("agents-live.log", source)


    def test_a_relative_window_narrows_monotonically(self) -> None:
        """The bound is compared as a string, so an unresolved one does
        not fail. `"2026-..." < "30m"` is true and discards everything;
        `< "1h"` is false and discards nothing. The same timeline
        answered "no events found" or "here is everything" depending on
        which word was typed."""
        directory = paths.repo_state_dir(self.root) / "logs"
        directory.mkdir(parents=True, exist_ok=True)
        now = datetime.now(timezone.utc)
        (directory / "windowed.jsonl").write_text("\n".join(
            json.dumps({
                "log_schema": 5,
                "ts": (now - timedelta(minutes=minutes)).isoformat(),
                "agent_name": "windowed", "phase": "done", "status": "ok",
            })
            for minutes in (5, 45, 90, 400)
        ) + "\n", encoding="utf-8")
        counts = [
            len(obs.load(obs.files(directory), since=window))
            for window in ("30m", "1h", "2h", "1d")
        ]
        self.assertEqual([1, 2, 3, 4], counts)
        self.assertEqual(counts, sorted(counts))

    def test_an_unreadable_window_is_refused_rather_than_applied(self) -> None:
        with self.assertRaises(ValueError) as caught:
            obs.query.resolve_since("not-a-time")
        self.assertIn("30m", str(caught.exception))

    def test_every_reader_resolves_the_window_the_same_way(self) -> None:
        """Two readers with two parsers is how one accepted `30m` and the
        other compared against the literal string."""
        self.assertIs(qlog._resolve_ts("30m") is None, False)
        for value in ("30m", "2 hours ago", "1d"):
            with self.subTest(value=value):
                self.assertEqual(
                    obs.query.resolve_since(value)[:16],
                    qlog._resolve_ts(value)[:16])

    def test_log_queries_preserve_usage_across_different_json_shapes(self) -> None:
        directory = self.root / "mixed-usage"
        directory.mkdir()
        values = [[], {"ai_credits": "0.25", "list_cost_usd": "0.01"}, None]
        for index, usage in enumerate(values):
            (directory / f"run-{index}.jsonl").write_text(json.dumps({
                "ts": "2026-09-11T00:00:00Z", "agent_name": "probe",
                "log_schema": 5, "run_id": str(index), "usage": usage,
                "attributes": [["level", None], ["duration_s", 1.25]],
            }) + "\n", encoding="utf-8")
        with qlog.duckdb.connect(":memory:") as connection:
            qlog.build_view(connection, [str(directory / "*.jsonl")])
            rows = connection.sql(
                "SELECT usage, duration_s FROM log ORDER BY run_id").fetchall()
        self.assertEqual(values, [
            json.loads(row[0]) if row[0] is not None else None for row in rows
        ])
        self.assertEqual([1.25] * len(values), [row[1] for row in rows])
        archive = directory / "archive"
        archive.mkdir()
        with qlog.duckdb.connect(":memory:") as connection:
            for log in directory.glob("*.jsonl"):
                parquet = archive / f"{log.stem}.parquet"
                connection.sql(
                    f"COPY (SELECT * FROM read_json_auto('{log}')) "
                    f"TO '{parquet}' (FORMAT PARQUET)")
            qlog.build_view(
                connection, [str(directory / "*.jsonl")], archives=archive)
            rows = connection.sql(
                "SELECT usage, duration_s FROM log ORDER BY run_id, _archive"
            ).fetchall()
        self.assertEqual([value for value in values for _ in range(2)], [
            json.loads(row[0]) if row[0] is not None else None for row in rows
        ])
        self.assertEqual([1.25] * (2 * len(values)), [row[1] for row in rows])

    def test_log_query_reads_legacy_attribute_maps_and_duplicate_keys(self) -> None:
        directory = self.root / "legacy-attributes"
        directory.mkdir()
        for name, attributes in (
            ("map", {"first": ["duration_s", 4.25]}),
            ("duplicate", [["duration_s", 1.25], ["duration_s", 9.0]]),
        ):
            (directory / f"{name}.jsonl").write_text(json.dumps({
                "ts": "2026-09-11T00:00:00Z", "agent_name": name,
                "log_schema": 5, "attributes": attributes,
            }) + "\n", encoding="utf-8")
        with qlog.duckdb.connect(":memory:") as connection:
            qlog.build_view(connection, [str(directory / "*.jsonl")])
            rows = connection.sql(
                "SELECT agent_name, duration_s FROM log ORDER BY agent_name").fetchall()
        self.assertEqual([("duplicate", 1.25), ("map", 4.25)], rows)

    def test_dashboard_activity_reads_parquet_only_history(self) -> None:
        directory = paths.repo_state_dir(self.root) / "logs"
        archive = directory / "archive"
        archive.mkdir(parents=True, exist_ok=True)
        source = directory / "source.jsonl"
        source.write_text(json.dumps({
            "log_schema": 5, "ts": datetime.now(timezone.utc).isoformat(),
            "agent_name": self.IDENTIFIER, "phase": "done", "status": "error",
            "run_id": "archived-run", "model": "archived-model",
        }) + "\n", encoding="utf-8")
        with qlog.duckdb.connect(":memory:") as connection:
            connection.sql(
                f"COPY (SELECT * FROM read_json_auto('{source}')) "
                f"TO '{archive / 'old.parquet'}' (FORMAT PARQUET)")
        source.unlink()
        errors, models, evidence = self._dashboard()._structured_log_snapshot(
            {self.IDENTIFIER: "failing-agent"}, directory)
        self.assertEqual({"failing-agent": 1}, errors)
        self.assertEqual({self.IDENTIFIER: "archived-model"}, models)
        self.assertEqual("available", evidence["state"])

    def test_schema_check_names_where_a_handler_record_is_invalid(self) -> None:
        """A count alone cannot tell a handler author what to fix."""
        directory = paths.repo_state_dir(self.root) / "logs"
        directory.mkdir(parents=True, exist_ok=True)
        log = directory / "handler.jsonl"
        log.write_text("\n".join([
            json.dumps({
                "log_schema": 5, "ts": "2026-08-01T00:00:00Z",
                "agent_name": "handler", "phase": "sync",
            }),
            json.dumps({"log_schema": 5, "agent_name": "handler"}),
            json.dumps({
                "log_schema": 4, "ts": "2026-08-01T00:02:00Z",
                "agent_name": "handler",
            }),
            json.dumps({
                "log_schema": "5", "ts": "2026-08-01T00:03:00Z",
                "agent_name": "handler",
            }),
            json.dumps({
                "log_schema": 5, "ts": "2026-08-01T00:04:00",
                "agent_name": "handler",
            }),
            "{not-json",
            json.dumps({
                "spec": 1, "timestamp": "not-a-time", "event": "run",
                "status": "success", "agent": "handler", "run_id": "bad-ts",
                "origin": "manual",
            }),
        ]) + "\n", encoding="utf-8")

        con = qlog.duckdb.connect(":memory:")
        patterns = [str(directory / "*.jsonl")]
        qlog.build_view(con, patterns)
        message = "; ".join(qlog.check_schema(con, patterns))

        self.assertIn("6 JSONL row(s)", message)
        self.assertIn(f"{log}: line 2: missing field(s): ts", message)
        self.assertIn(f"{log}: line 3: invalid field(s): log_schema", message)
        self.assertIn(f"{log}: line 4: invalid field(s): log_schema", message)
        self.assertIn(
            f"{log}: line 5: invalid field(s): ts (UTC offset required)",
            message,
        )

    def test_schema_check_includes_invalid_archive_rows(self) -> None:
        directory = paths.repo_state_dir(self.root) / "logs"
        archive = directory / "archive"
        archive.mkdir(parents=True)
        live = directory / "live.jsonl"
        live.write_text(json.dumps({
            "log_schema": 5, "ts": "2026-08-01T00:00:00Z",
            "agent_name": "handler",
        }) + "\n", encoding="utf-8")
        (archive / "heartbeat.log").write_text(
            "2026-08-01 heartbeat is healthy\n", encoding="utf-8")
        parquet = archive / "2026-08.parquet"
        writer = qlog.duckdb.connect(":memory:")
        writer.sql(
            "CREATE TABLE archived AS SELECT "
            "CAST(NULL AS VARCHAR) AS ts, "
            "'handler'::VARCHAR AS agent_name, 5::INTEGER AS log_schema"
        )
        writer.sql(
            f"COPY archived TO '{parquet}' (FORMAT PARQUET)"
        )

        con = qlog.duckdb.connect(":memory:")
        patterns = [str(directory / "*.jsonl")]
        qlog.build_view(con, patterns, archives=archive)
        message = "; ".join(qlog.check_schema(con, patterns))

        self.assertIn("1 JSONL row(s)", message)


    def test_health_follows_the_newest_run_not_the_last_one_read(self) -> None:
        """An agent whose history spans a rename has two log files, and
        the older sorts last (`-` before `.`), so reading order made a
        stale failure the current health: three successful runs and a
        green one 35 minutes ago still showed red."""
        directory = paths.repo_state_dir(self.root) / "logs"
        directory.mkdir(parents=True, exist_ok=True)
        identifier = "renamed-agent-abcdef1234"

        def record(moment: str, status: str) -> str:
            return json.dumps({
                "log_schema": 5, "ts": moment, "agent_name": identifier,
                "phase": "done", "status": status,
            })

        # The newer file sorts first, so the stale failure is read last.
        (directory / f"{identifier}.jsonl").write_text(
            record("2026-08-12T04:08:19.249904+00:00", "ok") + "\n",
            encoding="utf-8")
        (directory / "renamed-agent.jsonl").write_text(
            record("2026-08-11T16:06:30.128Z", "error") + "\n",
            encoding="utf-8")
        # The fixture only means something while the newer file is read
        # first, which is what puts the stale failure last.
        self.assertEqual(
            [f"{identifier}.jsonl", "renamed-agent.jsonl"],
            [path.name for path in obs.files(directory)])

        dashboard = self._dashboard()
        with mock.patch.object(dashboard, "LOGS_DIR", directory):
            last_ok, last_err, status = dashboard.last_run_index()[identifier]
        self.assertEqual("ok", status)
        self.assertEqual("2026-08-12T04:08:19.249904+00:00", last_ok)
        self.assertEqual("2026-08-11T16:06:30.128Z", last_err)


class TestFrameworkRetention(TempRepository):
    def test_maintenance_rotates_queryable_logs_and_skips_active_runs(self) -> None:
        (self.root / ".agents-live.toml").write_text(
            "retention_days = 1\n", encoding="utf-8")
        repos._add(str(self.root))
        state_dir = paths.repo_state_dir(self.root)
        logs = state_dir / "logs"
        log = logs / "retained.jsonl"
        old = datetime.now(timezone.utc) - timedelta(days=2)
        recent = datetime.now(timezone.utc) - timedelta(hours=1)
        for timestamp, run_id in ((old, "old"), (recent, "recent")):
            obs.record(log, obs.Event(
                timestamp=timestamp.isoformat(),
                event="run",
                status="success",
                repository=str(self.root),
                agent="retained",
                run_id=run_id,
                origin="clock",
            ))
        host_log = paths.host_logs_dir() / "host-retained.jsonl"
        obs.record(host_log, obs.Event(
            timestamp=old.isoformat(),
            event="admin",
            status="success",
            repository="",
            agent="host-retained",
            run_id="host-old",
            origin="maintenance",
        ))

        archive = logs / "archive"
        archive.mkdir()
        expired = archive / "expired.jsonl"
        expired.write_text("{}\n", encoding="utf-8")
        expired_time = (datetime.now(timezone.utc) - timedelta(days=2)).timestamp()
        os.utime(expired, (expired_time, expired_time))

        runs = state_dir / "runs" / "retained"
        inactive = runs / "inactive"
        inactive.mkdir(parents=True)
        inactive_output = inactive / "processor-output.json"
        inactive_output.write_text("old", encoding="utf-8")
        inactive_transcript = runs / "inactive-agent-1.json"
        inactive_transcript.write_text("old", encoding="utf-8")
        active_id = "active"
        active = runs / active_id
        active.mkdir()
        (active / ".active").write_text(
            json.dumps({"pid": os.getpid()}), encoding="ascii")
        active_output = active / "processor-output.json"
        active_output.write_text("in use", encoding="utf-8")
        active_pipeline = runs / f"{active_id}-pipeline.jsonl"
        active_pipeline.write_text("in use", encoding="utf-8")
        for artifact in (
            inactive_output, inactive_transcript, active_output, active_pipeline,
        ):
            os.utime(artifact, (expired_time, expired_time))

        result = mock.Mock(done=(), failed=(), health=runtime.Health(True))
        collected = lifecycle.Collected((), ())
        with (
            isolated_host(self.root),
            mock.patch.object(
                internal.lifecycle, "commit_maintenance", return_value=result),
            mock.patch.object(
                internal.convergence, "assess", side_effect=lambda result, **_kwargs: result),
            mock.patch.object(
                internal.lifecycle, "collect", return_value=collected),
        ):
            self.assertEqual(0, internal.main(["maintain", "--quiet"]))

        self.assertFalse(log.exists())
        self.assertFalse(expired.exists())
        self.assertFalse(inactive_output.exists())
        tombstone = json.loads(inactive_transcript.read_text(encoding="utf-8"))
        self.assertIn("pruned_at", tombstone)
        self.assertNotIn("stdout", tombstone)
        self.assertTrue(active_output.exists())
        self.assertTrue(active_pipeline.exists())
        self.assertEqual(
            {"old", "recent"},
            {str(record["run_id"]) for record in obs.load(obs.files(logs))},
        )

        connection = qlog.duckdb.connect(":memory:")
        qlog.build_view(
            connection, [str(logs / "*.jsonl")], archives=archive)
        self.assertEqual(
            [(2, True)],
            connection.sql(
                "SELECT count(*), bool_and(_archive) FROM log").fetchall(),
        )
        host_connection = qlog.duckdb.connect(":memory:")
        qlog.build_view(
            host_connection, qlog.all_log_globs(), archives=qlog.archive_dirs())
        self.assertEqual(
            [(1, True)],
            host_connection.sql(
                "SELECT count(*), bool_and(_archive) FROM log "
                "WHERE agent_name = 'host-retained'").fetchall(),
        )
        maintenance = [
            record for record in obs.load(obs.files(paths.host_logs_dir()))
            if record.get("operation") == "maintenance"
            and record.get("status") == "ok"
        ][-1]
        self.assertEqual(2, maintenance["rotated_logs"])
        self.assertEqual(1, maintenance["removed_archives"])
        self.assertEqual(2, maintenance["removed_run_artifacts"])


class TestProviderOutputSurvivesItsFooter(unittest.TestCase):
    """A provider CLI's own chatter must not fail a run that produced output.

    A copilot release began printing a session footer after the answer.
    The extractor parsed the whole text, so an agent that had done its
    work, emitted valid JSON, and exited zero was recorded as
    `output_parse_error`. Stripping footers by prefix means chasing every
    release; finding the value does not.
    """

    FOOTER = (
        "\n\nChanges    +0 -0\n"
        "AI Credits 22.7 (1m 5s)\n"
        "Tokens     \u2191 85.0k (40.4k cached) \u2022 \u2193 7.0k (1.2k reasoning)\n"
        "Resume     copilot --resume=785fa91c-24b3-4ae5-a200-8124fd6a6c9c\n"
    )

    def test_a_session_footer_does_not_hide_the_answer(self) -> None:
        payload = {"diagnosisDate": "2026-08-12", "groups": [{"severity": "noise"}]}
        text = json.dumps(payload) + self.FOOTER
        self.assertEqual(payload, port._extract_json(text))

    def test_a_fenced_block_still_wins_over_surrounding_prose(self) -> None:
        text = (
            "Here is the result:\n\n```json\n{\"chosen\": true}\n```\n"
            + self.FOOTER)
        self.assertEqual({"chosen": True}, port._extract_json(text))

    def test_the_last_complete_value_is_the_answer(self) -> None:
        """Preamble can contain braces of its own; the answer is last."""
        text = ('note: {"draft": 1} was superseded\n'
                '{"final": 2}' + self.FOOTER)
        self.assertEqual({"final": 2}, port._extract_json(text))

    def test_output_with_no_json_at_all_still_reports_none(self) -> None:
        self.assertIsNone(port._extract_json("no value here" + self.FOOTER))
        self.assertIsNone(port._extract_json("{unbalanced" + self.FOOTER))


class TestPendingUpgradeIdentity(TempRepository):
    """A durable record outlives the process it names.

    The handoff is single-flight, so a pid that reads as alive when it is
    really a different process refuses every later upgrade instead of
    merely reporting stale information.
    """

    def _reference(self, *, created_at: float = 1000.0) -> ProcessRef:
        return ProcessRef(
            4321, created_at, "powershell.exe", "upgrade", "operation-1")

    def test_a_reused_pid_is_not_the_helper_that_was_started(self) -> None:
        with (
            mock.patch.object(hostruntime, "is_alive", return_value=True),
            mock.patch.object(
                hostruntime, "process_start_time", return_value=5000.0),
        ):
            self.assertFalse(WindowsProcesses().alive(self._reference()))

    def test_the_same_process_still_counts_as_running(self) -> None:
        with (
            mock.patch.object(hostruntime, "is_alive", return_value=True),
            mock.patch.object(
                hostruntime, "process_start_time", return_value=1000.4),
        ):
            self.assertTrue(WindowsProcesses().alive(self._reference()))

    def test_an_unknown_start_time_is_not_treated_as_a_mismatch(self) -> None:
        """Unavailable is not evidence. Refusing on it would abandon a
        live upgrade and let a second one race the same environment."""
        with (
            mock.patch.object(hostruntime, "is_alive", return_value=True),
            mock.patch.object(
                hostruntime, "process_start_time", return_value=None),
        ):
            self.assertTrue(WindowsProcesses().alive(self._reference()))

    def test_a_dead_pid_is_never_running(self) -> None:
        with mock.patch.object(hostruntime, "is_alive", return_value=False):
            self.assertFalse(WindowsProcesses().alive(self._reference()))

    def test_the_start_time_probe_answers_for_this_process(self) -> None:
        """The guard is only as good as the primitive under it."""
        started = hostruntime.process_start_time(os.getpid())
        self.assertIsNotNone(started)
        self.assertLess(abs(time.time() - started), 3600)
        self.assertIsNone(hostruntime.process_start_time(999_999_999))


class TestWatcherInventory(TempRepository):
    def setUp(self) -> None:
        super().setUp()
        self.environment = self.root / "installation"
        self.cli = self.environment / "Scripts" / "agents-live.exe"

    def metadata(self, name: str, origin: str | None = None) -> str:
        return artifacts.encode(artifacts.InvocationMetadata(
            "0123456789abcdef01234567", f"repo:{self.root}",
            f"agent:{name}", origin))

    def command(
        self, *arguments: str, child: bool = False,
        launcher: Path | None = None,
    ) -> str:
        argv = [str(launcher or self.cli), "--repo", str(self.root), *arguments]
        if child:
            argv.insert(0, str(self.environment / "Scripts" / "python.exe"))
        return subprocess.list2cmdline(argv) if os.name == "nt" else " ".join(argv)

    def inventory(
        self, rows: list[tuple[int, str]],
    ) -> list[tuple[int, str, str | None]]:
        with mock.patch.object(hostruntime, "process_command_lines", return_value=rows):
            return uninstall.watchers_on_host(under=self.environment)

    def test_scheduled_runs_with_metadata_are_not_watchers(self) -> None:
        for origin in ("clock", "boot"):
            with self.subTest(origin=origin):
                arguments = ("run", "--metadata", self.metadata("scheduled", origin),
                             "--name", "scheduled", "--quiet")
                self.assertEqual([], self.inventory([
                    (101, self.command(*arguments)),
                    (102, self.command(*arguments, child=True)),
                ]))

    def test_manual_runs_with_metadata_are_not_watchers(self) -> None:
        for name in ("manual", "watch-loop"):
            with self.subTest(name=name):
                arguments = ("run", name, "--metadata", self.metadata(name))
                self.assertEqual([], self.inventory([
                    (101, self.command(*arguments)),
                    (102, self.command(*arguments, child=True)),
                ]))

    def test_other_roles_and_watcher_argument_values_are_not_watchers(self) -> None:
        for arguments in (
            ("internal", "maintain"),
            ("internal", "liveness"),
            ("dashboard",),
            ("status", "watch-loop"),
            ("run", "sample", "--", "internal", "watch-loop", "sample"),
            ("run", "sample", "--watch-loop", "sample"),
        ):
            for metadata in ((), ("--metadata", self.metadata("sample"))):
                with self.subTest(role=arguments[0], marked=bool(metadata)):
                    self.assertEqual([], self.inventory([(
                        101, self.command(*metadata, *arguments),
                    )]))

    def test_real_watchers_take_identity_from_metadata(self) -> None:
        metadata = self.metadata("canonical-watcher")
        for arguments in (
            ("--metadata", metadata, "internal", "watch-loop", "positional"),
            ("internal", "--metadata", metadata, "watch-loop", "positional"),
            ("internal", "watch-loop", "--metadata", metadata, "positional"),
            ("--json", "internal", "watch-loop", "positional", "--metadata", metadata),
        ):
            with self.subTest(arguments=arguments):
                self.assertEqual(
                    [(101, "canonical-watcher", str(self.root))],
                    self.inventory([(101, self.command(*arguments))]))

    def test_legacy_watcher_arguments_remain_inventory_evidence(self) -> None:
        for launcher, arguments in (
            (self.cli, ("watch-loop", "legacy")),
            (self.cli, ("--watch-loop", "legacy")),
            (self.cli, ("internal", "watch-loop", "legacy")),
            (self.environment / "activate.py", ("--watch-loop", "legacy")),
            (self.environment / "activate.py", ("watch-loop", "legacy")),
        ):
            with self.subTest(launcher=launcher.name, arguments=arguments):
                self.assertEqual(
                    [(101, "legacy", str(self.root))],
                    self.inventory([(101, self.command(*arguments, launcher=launcher))]))

    def test_watcher_launcher_and_child_deduplicate_without_scheduled_work(self) -> None:
        script = runpy.run_path(str(REPOSITORY / "tools" / "local-deploy.py"))
        arguments = ("internal", "watch-loop", "--metadata",
                     self.metadata("watcher"), "watcher")
        found = self.inventory([
            (101, self.command(*arguments)),
            (102, self.command(*arguments, child=True)),
            (103, self.command(
                "run", "--metadata", self.metadata("scheduled", "clock"),
                "--name", "scheduled", "--quiet")),
        ])
        self.assertEqual(
            ((str(self.root), "watcher"),), script["_logical_watchers"](found))
        self.assertEqual([101, 102], [pid for pid, _name, _project in found])

    def test_uninstall_stops_only_owned_watchers_and_reports_survivors(self) -> None:
        arguments = ("internal", "watch-loop", "--metadata",
                     self.metadata("watcher"), "watcher")
        rows = [
            (101, self.command(*arguments)),
            (102, self.command(*arguments, child=True)),
            (103, self.command(
                "run", "--metadata", self.metadata("scheduled", "clock"),
                "--name", "scheduled", "--quiet")),
            (104, self.command("run", "manual", "--metadata", self.metadata("manual"))),
            (105, self.command(
                *arguments, launcher=self.root / "other" / "agents-live.exe")),
        ]
        with (
            mock.patch.object(hostruntime, "process_command_lines", return_value=rows),
            mock.patch.object(hostruntime, "terminate") as terminate,
            mock.patch.object(hostruntime, "is_alive", side_effect=lambda pid: pid == 102),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            survivors = uninstall._stop_own_watchers(self.environment)
        self.assertEqual([
            mock.call(101, grace_s=uninstall._WATCHER_GRACE_S),
            mock.call(102, grace_s=uninstall._WATCHER_GRACE_S),
        ], terminate.call_args_list)
        self.assertEqual([(102, "watcher", str(self.root))], survivors)

    def test_nonwatcher_inventory_exclusion_still_refuses_maintenance(self) -> None:
        for arguments in (
            ("internal", "maintain", "--metadata", self.metadata("maintenance")),
        ):
            with self.subTest(arguments=arguments):
                command = self.command(*arguments, launcher=(
                    self.environment / "versions" / "1.2.3" / "Scripts" / "agents-live.exe"))
                with mock.patch.object(hostruntime, "process_command_lines", return_value=[
                    (os.getpid(), "synthetic validation process"),
                    (101, command),
                ]):
                    self.assertEqual([], uninstall.watchers_on_host(under=self.environment))
                    with self.assertRaisesRegex(
                            deploy.generation.GenerationError, "runtime process 101"):
                        install_generation._require_idle(self.environment)

    def test_active_run_lock_does_not_block_activation_after_inventory_exclusion(self) -> None:
        command = self.command(
            "run", "--metadata", self.metadata("scheduled", "clock"),
            "--name", "scheduled", "--quiet")
        lock = paths.repo_state_dir(self.root) / "locks" / "scheduled.lock"
        lock.parent.mkdir(parents=True)
        lock.write_text(json.dumps({"pid": 101}), encoding="ascii")
        with (
            mock.patch.object(hostruntime, "process_command_lines", return_value=[
                (os.getpid(), "synthetic validation process"), (101, command),
            ]),
        ):
            self.assertEqual([], uninstall.watchers_on_host(under=self.environment))
            install_generation._require_idle(self.environment)


class TestWindowsDetachedProcess(unittest.TestCase):
    """Detached watchers outlive maintenance without opening a terminal."""

    @unittest.skipUnless(os.name == "nt", "Windows launcher process policy")
    def test_dashboard_collector_cleanup_stops_its_entire_process_tree(self) -> None:
        from agents_live.cli.scripts.dashboard_collection import DashboardCollector

        script = """
import json, os, subprocess, sys, time
child = subprocess.Popen(
    [sys.executable, "-c", "import time; time.sleep(60)"],
    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    creationflags=subprocess.CREATE_NO_WINDOW)
print(json.dumps([os.getpid(), child.pid]), flush=True)
time.sleep(60)
"""
        process = subprocess.Popen(
            [sys.executable, "-u", "-c", script],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            text=True, creationflags=subprocess.CREATE_NO_WINDOW)
        collector = DashboardCollector()
        collector._process = process
        owned = []
        try:
            assert process.stdout is not None
            owned = json.loads(process.stdout.readline())
            self.assertTrue(all(hostruntime.is_alive(pid) for pid in owned))
            collector.close()
            self.assertFalse(any(hostruntime.is_alive(pid) for pid in owned))
        finally:
            for pid in reversed(owned):
                if hostruntime.is_alive(pid):
                    hostruntime.terminate(pid, grace_s=2)
            if process.poll() is None:
                hostruntime.terminate(process.pid, grace_s=2)
            collector.close()

    def test_owned_watchers_use_hidden_process_discovery(self) -> None:
        metadata = artifacts.encode(artifacts.InvocationMetadata(
            "0123456789abcdef01234567",
            "repo:C:/work/sample",
            "agent:sample",
        ))
        command = (
            "C:/tools/agents-live.exe --repo C:/work/sample internal "
            f"watch-loop --metadata {metadata} sample"
        )
        with (
            mock.patch.object(
                hostruntime, "process_command_lines",
                return_value=[(42, command)]),
            mock.patch.object(
                hostruntime, "process_start_time", return_value=123.5),
        ):
            found = WindowsProcesses().owned("watcher")

        with mock.patch.object(
            windowshost, "cli_executable_path",
            return_value=Path("C:/tools/agents-live.exe"),
        ):
            desired = windowshost.WindowsHost().render(Subscription(
                "0123456789abcdef01234567", "repo:C:/work/sample",
                "agent:sample", "watch", "docs/** debounce 1s"))
        self.assertEqual([
            ProcessRef(42, 123.5, "agents-live.exe", "watcher",
                       desired.key, desired.fingerprint),
        ], found)

    def test_python_launcher_child_retains_generation_fingerprint(self) -> None:
        metadata = artifacts.encode(artifacts.InvocationMetadata(
            "0123456789abcdef01234567", "repo:C:/work/sample", "agent:sample"))
        arguments = (
            " --repo C:/work/sample internal watch-loop "
            f"--metadata {metadata} sample")
        command = "C:/tools/current/agents-live.exe" + arguments
        with (
            mock.patch.object(hostruntime, "process_command_lines", return_value=[
                (41, command),
                (42, "C:/tools/current/python.exe " + command),
                (43, "C:/tools/old/python.exe C:/tools/old/agents-live.exe" + arguments),
            ]),
            mock.patch.object(hostruntime, "process_start_time", return_value=123.5),
        ):
            found = WindowsProcesses().owned("watcher")
        self.assertEqual(3, len(found))
        self.assertEqual(found[0].fingerprint, found[1].fingerprint)
        self.assertNotEqual(found[0].fingerprint, found[2].fingerprint)

    def test_termination_uses_native_process_policy(self) -> None:
        reference = ProcessRef(
            42, 123.5, "agents-live.exe", "watcher", "key", "fingerprint")
        with (
            mock.patch.object(WindowsProcesses, "alive", return_value=True),
            mock.patch.object(hostruntime, "terminate") as terminate,
        ):
            WindowsProcesses().terminate(reference)

        terminate.assert_called_once_with(42)

    def test_a_detached_watcher_uses_host_spawn_policy(self) -> None:
        from agents_live.runtime import watcher
        process = mock.Mock(pid=42, created_at=1)
        with mock.patch.object(
                watcher, "spawn", return_value=process) as spawn:
            WindowsProcesses().spawn_detached(
                ["agents-live.exe", "internal", "watch-loop", "sample"],
                role="watcher",
                key="subscription",
                fingerprint="fingerprint",
            )

        spawn.assert_called_once_with(
            ["agents-live.exe", "internal", "watch-loop", "sample"],
            cwd=None,
            key="subscription",
            stdout=subprocess.DEVNULL,
        )

    @unittest.skipUnless(sys.platform == "win32", "Windows console behavior")
    def test_a_detached_watcher_owns_a_console_nobody_can_see(self) -> None:
        source = (
            "import ctypes, pathlib, sys\n"
            "kernel32 = ctypes.windll.kernel32\n"
            "pathlib.Path(sys.argv[1]).write_text("
            "f'{kernel32.GetConsoleCP()} {kernel32.GetConsoleWindow()}', "
            "encoding='utf-8')\n"
        )
        with tempfile.TemporaryDirectory() as temporary:
            result = Path(temporary) / "console.txt"
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", ResourceWarning)
                WindowsProcesses().spawn_detached(
                    [sys.executable, "-c", source, str(result)],
                    role="provider-child",
                    key="subscription",
                    fingerprint="fingerprint",
                )
            deadline = time.monotonic() + 10
            while not result.exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertTrue(result.exists(), "detached child produced no result")
            code_page, console_window = result.read_text(
                encoding="utf-8").split()

        self.assertNotEqual("0", code_page)
        self.assertEqual("0", console_window)


class TestConcurrentAppendersKeepRecordsWhole(TempRepository):
    """Several processes append to one log, and a split record is lost.

    Watchers, scheduled runs, and the maintenance loop share these files.
    A live deployment accumulated 11,577 records spliced into each other,
    and because every reader skips what it cannot decode, the history
    simply went missing.

    The race itself is not reliably reproducible - four writers against a
    text-mode stream pass most of the time - so what is asserted is the
    mechanism that makes it impossible: one record leaves in one write,
    at a position the kernel chooses.
    """

    def _event(self, size: int = 40000):
        return obs.create(
            "done", "ok", repository="/repo", agent="writer",
            run_id="run-1", origin="test", message="x" * size)

    def test_one_record_leaves_in_one_write(self) -> None:
        log = paths.repo_state_dir(self.root) / "logs" / "shared.jsonl"
        log.parent.mkdir(parents=True, exist_ok=True)
        sizes: list[int] = []
        flags: list[int] = []
        real_write, real_open = os.write, os.open

        def counting_write(descriptor, data):
            sizes.append(len(data))
            return real_write(descriptor, data)

        def recording_open(path, opened_flags, *rest):
            flags.append(opened_flags)
            return real_open(path, opened_flags, *rest)

        for size in (10, 40000):
            with self.subTest(size=size):
                sizes.clear()
                flags.clear()
                with (
                    mock.patch.object(obs.events.os, "write", counting_write),
                    mock.patch.object(obs.events.os, "open", recording_open),
                ):
                    obs.record(log, self._event(size))
                self.assertEqual(
                    1, len(sizes),
                    f"record left in {len(sizes)} writes: {sizes}")
                self.assertTrue(flags and flags[0] & os.O_APPEND)

    def test_the_records_written_are_the_records_read_back(self) -> None:
        log = paths.repo_state_dir(self.root) / "logs" / "shared.jsonl"
        log.parent.mkdir(parents=True, exist_ok=True)
        for _ in range(20):
            obs.record(log, self._event(4000))
        lines = log.read_text(encoding="utf-8").splitlines()
        self.assertEqual(20, len(lines))
        self.assertEqual(20, len([json.loads(line) for line in lines]))

    def test_lost_history_is_counted_rather_than_skipped_in_silence(self) -> None:
        """A dropped line looks exactly like one that was never written."""
        directory = paths.repo_state_dir(self.root) / "logs"
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "torn.jsonl").write_text("\n".join([
            '{"log_schema":5,"ts":"2026-08-01T00:00:00Z","agent_name":"a",'
            '"phase":"done","status":"ok"}',
            '{"ts":"2026-08-01T00:01:00Z",{"ts":"2026-08-01T00:02:00Z"}',
            "",
            "not-json",
        ]) + "\n", encoding="utf-8")
        (directory / "dashboard-transcript.log").write_text(
            "Run completed\nhandler output\n", encoding="utf-8")
        self.assertEqual(2, obs.query.damaged(obs.files(directory)))
        self.assertEqual(1, len(obs.load(obs.files(directory))))


class TestStateSurvivesAConcurrentReader(TempRepository):
    """One process reading a state file must not fail another's write.

    Every durable file this tool keeps - started intent, the dashboard
    registry, health and update records - is written through
    `atomic_write_text`. On POSIX the concluding `rename` succeeds no
    matter who holds the target open, so the primitive read as safe.
    Windows refuses with `ERROR_ACCESS_DENIED` while any process holds
    the destination open without `FILE_SHARE_DELETE`, which every plain
    `open()` omits. So one command merely *reading* a state file made
    another's write fail outright, and the same hold is what antivirus
    and search indexers take on a freshly written file.

    That surfaced as a traceback from `dashboard`, but the registry it
    failed on is the least of the files involved: the same primitive
    records which agents are started.
    """

    def _target(self) -> Path:
        target = paths.repo_state_dir(self.root) / "registry.json"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("original\n", encoding="utf-8")
        return target

    def test_a_write_waits_out_a_reader_holding_the_destination(self) -> None:
        target = self._target()
        reader = target.open("r", encoding="utf-8")
        timer = threading.Timer(0.2, reader.close)
        timer.start()
        try:
            paths.atomic_write_text(target, "replacement\n")
        finally:
            timer.cancel()
            reader.close()
        self.assertEqual("replacement\n", target.read_text(encoding="utf-8"))

    def test_a_destination_that_never_frees_still_reports_the_failure(self) -> None:
        """Waiting must not become swallowing: a real block still raises."""
        target = self._target()
        with mock.patch.object(
                paths.os, "replace",
                side_effect=PermissionError(13, "held")):
            with self.assertRaises(PermissionError):
                paths.atomic_write_text(target, "replacement\n")
        self.assertEqual("original\n", target.read_text(encoding="utf-8"))
        self.assertEqual(
            [], [entry for entry in target.parent.iterdir()
                 if entry.name.startswith(f".{target.name}.")],
            "a failed write left its temp file behind")

    def test_waiting_is_bounded(self) -> None:
        """An unavailable destination fails in seconds, not never."""
        target = self._target()
        with mock.patch.object(
                paths.os, "replace",
                side_effect=PermissionError(13, "held")):
            started = time.monotonic()
            with self.assertRaises(PermissionError):
                paths.atomic_write_text(target, "replacement\n")
            waited = time.monotonic() - started
        self.assertLess(waited, 30.0, f"waited {waited:.1f}s before failing")


class TestWatcherExitEvidence(TempRepository):
    def setUp(self) -> None:
        super().setUp()
        self.enterContext(isolated_host(self.root))

    def _records(self):
        return obs.load(obs.files(paths.repo_state_dir(self.root) / "logs"))

    def _wait(self, predicate):
        deadline = time.monotonic() + 15
        sharing_error = None
        while time.monotonic() < deadline:
            try:
                if predicate():
                    return
            except PermissionError as exc:
                sharing_error = exc
            time.sleep(0.02)
        self.fail("synthetic watcher did not reach its expected state"
                  + (f": {sharing_error}" if sharing_error else ""))

    def _reference(self, session):
        from agents_live.runtime import watcher
        self._wait(lambda: bool(watcher._read(session / "child.json")))
        child = watcher._read(session / "child.json")
        return ProcessRef(child["pid"], child["created_at"], "python", "watcher",
                          key=child["key"], fingerprint="synthetic")

    def test_observer_startup_waits_for_slow_child_identity(self):
        from agents_live.runtime import watcher
        clock = {"now": 0.0}
        observer = mock.Mock()
        observer.poll.return_value = None

        def read(path):
            if Path(path).name == "child.json" and clock["now"] >= 6:
                return {"pid": 42, "created_at": 1.0}
            return {}

        def sleep(_seconds):
            clock["now"] += 1

        with (
            mock.patch.object(watcher.system, "spawn_detached", return_value=observer),
            mock.patch.object(watcher, "_read", side_effect=read),
            mock.patch.object(watcher.time, "monotonic", side_effect=lambda: clock["now"]),
            mock.patch.object(watcher.time, "sleep", side_effect=sleep),
        ):
            started = watcher.spawn([sys.executable, "-m", "agents_live.runtime.watcher"],
                                    cwd=self.root)

        self.assertEqual(42, started.pid)

    def test_stop_without_matching_session_records_a_valid_agent(self):
        from agents_live.runtime import watcher
        reference = ProcessRef(987654, 1.0, "missing-watcher", "watcher", key="missing")

        watcher.stop(
            reference, reason="activation", operation="activation",
            repository=str(self.root), agent="")

        directory = paths.repo_state_dir(self.root) / "logs"
        patterns = [str(directory / "*.jsonl")]
        with qlog.duckdb.connect(":memory:") as connection:
            qlog.build_view(connection, patterns)
            self.assertEqual([], qlog.check_schema(connection, patterns))
        records = self._records()
        self.assertEqual(["watcher"], [row["agent_name"] for row in records])

    @unittest.skipUnless(os.name == "nt", "native Windows file sharing")
    def test_snapshot_poll_waits_for_an_open_file_to_allow_reads(self):
        import ctypes
        from ctypes import wintypes

        snapshot = self.root / "stderr.txt"
        snapshot.write_text("captured stderr", encoding="utf-8")
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.CreateFileW.argtypes = (
            wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
            wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE)
        kernel.CreateFileW.restype = wintypes.HANDLE
        kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
        kernel.CloseHandle.restype = wintypes.BOOL
        handle = kernel.CreateFileW(str(snapshot), 0x80000000, 0, None, 3, 0, None)
        self.assertNotEqual(ctypes.c_void_p(-1).value, handle, ctypes.get_last_error())
        release = threading.Timer(0.2, kernel.CloseHandle, args=(handle,))
        try:
            with self.assertRaises(PermissionError):
                snapshot.read_text(encoding="utf-8")
            with (
                mock.patch.object(time, "monotonic", side_effect=[0, 0, 16]),
                mock.patch.object(time, "sleep"),
                self.assertRaisesRegex(AssertionError, "Permission denied"),
            ):
                self._wait(lambda: snapshot.read_text(encoding="utf-8") == "captured stderr")
            release.start()
            self._wait(lambda: snapshot.read_text(encoding="utf-8") == "captured stderr")
        finally:
            if release.ident is None:
                kernel.CloseHandle(handle)
            else:
                release.join(timeout=5)
        self.assertFalse(release.is_alive())

    def test_observer_launch_uses_target_generation_and_preserves_session(self):
        from agents_live.cli.main import main as cli_main
        from agents_live.runtime import watcher
        subscription = Subscription.create(
            scope=f"repo:{self.root}", target="agent:sample", kind="watch", trigger="src/**")
        target_cli = str(self.root / "selected-runtime" / "selected-command")
        target_python = str(self.root / "selected-runtime" / "target-python")
        retired_python = str(self.root / "retired-runtime" / "caller-python")
        posix = PosixHost().render(subscription)
        with mock.patch.object(windowshost, "cli_executable_path", return_value=Path(target_cli)):
            windows = windowshost.WindowsHost().render(subscription)
        cases = [
            ((target_cli, *posix.watcher_argv[1:]), True),
            (list(windows.watcher_argv), True),
            ([target_cli, "internal", "watch-loop", "sample"], True),
            ([target_python, "-c", "pass"], False),
            ([target_python, "-m", "synthetic_child"], False),
            ([target_python, str(self.root / "synthetic_child.py")], False),
        ]
        for argv, is_cli in cases:
            with self.subTest(argv=argv):
                launched = []

                def launch(command, **kwargs):
                    session = Path(command[-1])
                    prefix = argv[:3] if argv[1] == "--repo" else argv[:1]
                    expected = (
                        [*prefix, "internal", "watch-observe", str(session)] if is_cli else
                        [argv[0], "-m", "agents_live.runtime.watcher", str(session)])
                    self.assertEqual(expected, command)
                    self.assertNotIn(retired_python, command)
                    self.assertEqual({
                        "cwd": self.root, "stdout": subprocess.PIPE, "breakaway": True,
                    }, kwargs)
                    request = watcher._read(session / "request.json")
                    self.assertEqual(list(argv), request["argv"])
                    self.assertEqual(str(self.root), request["repository"])
                    self.assertEqual(str(self.root), request["cwd"])
                    self.assertEqual(subscription.key, request["key"])
                    self.assertEqual(session.name, request["run_id"])
                    if is_cli and "--metadata" in argv:
                        self.assertEqual("sample", request["agent"])
                        self.assertEqual(subscription.key, artifacts.from_argv(request["argv"]).id)
                    watcher._write(session / "child.json", {"pid": 42, "created_at": 123.5})
                    launched.append((command, session))
                    return mock.Mock()

                with (
                    mock.patch.object(sys, "executable", retired_python),
                    mock.patch.dict(os.environ, {watcher.SESSION_ENV: "retiring-session"}),
                    mock.patch.object(hostruntime, "spawn_detached", side_effect=launch),
                ):
                    child = watcher.spawn(argv, cwd=self.root, key=subscription.key,
                                          stdout=subprocess.PIPE)
                self.assertEqual((42, 123.5), (child.pid, child.created_at))
                command, session = launched[0]
                request = watcher._read(session / "request.json")
                if is_cli:
                    with (
                        mock.patch.object(sys, "argv", [target_cli]),
                        mock.patch.object(watcher, "supervise", return_value=0) as observe,
                    ):
                        self.assertEqual(0, cli_main(command[1:]))
                    observe.assert_called_once_with(session)
                    self.assertEqual(request, watcher._read(session / "request.json"))
                    from agents_live.runtime.hosts import processes
                    self.assertIsNone(processes._watcher_name(command[1:]))

    def test_watcher_spawn_and_convergence_use_stable_cwd_not_ephemeral_caller_cwd(self):
        """Detached watch-observe and watch-loop never inherit an ephemeral caller cwd (#696)."""
        from agents_live.runtime import convergence, watcher

        subscription = Subscription.create(
            scope=f"repo:{self.root}", target="agent:sample", kind="watch", trigger="src/**")
        rendered = PosixHost().render(subscription)
        spawn_calls: list[dict] = []

        class RecordingSupervisor(MemoryHost().supervisor.__class__):
            def spawn_detached(self, argv, *, role, key="", fingerprint="", cwd=None, **kwargs):
                spawn_calls.append({"argv": tuple(argv), "role": role, "key": key, "cwd": cwd})
                return super().spawn_detached(
                    argv, role=role, key=key, fingerprint=fingerprint, cwd=cwd, **kwargs)

        host = MemoryHost()
        host.supervisor = RecordingSupervisor()
        prepared = convergence.plan((subscription,), installed=(), watchers=(), _host=host)
        result = convergence.commit(prepared, prepare=False)
        self.assertFalse(result.failed)
        self.assertEqual(1, len(spawn_calls))
        self.assertEqual(str(self.root), spawn_calls[0]["cwd"])

        # When cwd is omitted, watcher.spawn resolves the repo root from argv metadata
        # for both observer and child, and falls back to Path.home() when no repo exists.
        for argv, expected_cwd in (
            (list(rendered.watcher_argv), str(self.root)),
            ([sys.executable, "-c", "pass"], str(Path.home())),
        ):
            with self.subTest(argv=argv):
                observer_cwds: list[object] = []

                def fake_spawn(command, **kwargs):
                    session = Path(command[-1])
                    observer_cwds.append(kwargs.get("cwd"))
                    watcher._write(session / "child.json", {"pid": 99, "created_at": 100.0})
                    return mock.Mock()

                with mock.patch.object(hostruntime, "spawn_detached", side_effect=fake_spawn):
                    watcher.spawn(argv, cwd=None, key=subscription.key)
                self.assertEqual([expected_cwd], observer_cwds)

        # End-to-end: spawning a live watcher from an ephemeral TemporaryDirectory
        # must allow TemporaryDirectory.__exit__ to delete the directory without WinError 32.
        marker = self.root / "watcher-cwd.txt"
        child_code = (
            "import os, time\n"
            "from pathlib import Path\n"
            f"Path({str(marker)!r}).write_text(os.getcwd(), encoding='utf-8')\n"
            "time.sleep(30)\n"
        )
        child = None
        session = None
        try:
            with (
                allow_native_runtime(),
                mock.patch.dict(os.environ, {"PYTHONPATH": str(REPOSITORY / "src")}),
                tempfile.TemporaryDirectory(prefix="agents-live-ephemeral-") as ephemeral,
            ):
                with contextlib.chdir(ephemeral):
                    child = watcher.spawn(
                        [sys.executable, "-c", child_code],
                        cwd=None,
                        key="stable-cwd-test",
                    )
                identity = watcher._read(watcher._home() / "pids" / f"{child.pid}.json")
                session = Path(identity["session"])
                self._wait(lambda: marker.is_file())
            self.assertFalse(Path(ephemeral).exists())
            self.assertEqual(
                Path.home().resolve(),
                Path(marker.read_text(encoding="utf-8")).resolve(),
            )
        finally:
            if child is not None and hostruntime.is_alive(child.pid):
                hostruntime.terminate(child.pid, grace_s=0.1)
            if session is not None:
                self._wait(lambda: (session / "exit.json").is_file())
            if child is not None:
                self._wait(lambda: not (watcher._home() / "pids" / f"{child.pid}.json").exists())

    @unittest.skipUnless(os.name == "nt", "native Windows job ownership")
    def test_replacement_outlives_retiring_watcher_job_and_keeps_exit_receipt(self):
        from agents_live.runtime import watcher
        marker = self.root / "replacement.json"
        replacement = "import os, time; os.write(2, b'replacement evidence'); time.sleep(20)"
        retiring = (
            "import json, sys\n"
            "from pathlib import Path\n"
            "from tests.host_safety import native_guard, allow_native_runtime\n"
            "from agents_live.runtime import watcher\n"
            "with native_guard(), allow_native_runtime():\n"
            f" child = watcher.spawn([sys.executable, '-c', {replacement!r}], "
            f"cwd={str(REPOSITORY)!r}, key='replacement')\n"
            " identity = watcher._read(watcher._home() / 'pids' / f'{child.pid}.json')\n"
            f" Path({str(marker)!r}).write_text(json.dumps(identity), encoding='utf-8')\n")
        with mock.patch.dict(os.environ, {"PYTHONPATH": os.pathsep.join(
                (str(REPOSITORY), str(REPOSITORY / "src")))}):
            session = watcher.prepare([sys.executable, "-c", retiring], cwd=self.root)
            code = watcher.supervise(session)
        replacement_identity = json.loads(marker.read_text(encoding="utf-8"))
        pid = replacement_identity["pid"]
        replacement_session = Path(replacement_identity["session"])
        try:
            self.assertEqual(0, code, watcher._read(session / "exit.json"))
            self.assertTrue(hostruntime.is_alive(pid), "old job cleanup killed replacement")
            self.assertFalse((replacement_session / "exit.json").exists())
            self._wait(lambda: (replacement_session / "stderr.txt").exists()
                       and "replacement evidence" in (replacement_session / "stderr.txt").read_text())
        finally:
            if hostruntime.is_alive(pid):
                hostruntime.terminate(pid, grace_s=0.1)
            self._wait(lambda: (replacement_session / "exit.json").is_file())
            # The detached observer writes exit.json before its event and pid-index
            # cleanup; wait for that last step so teardown does not race it (#593).
            self._wait(lambda: not (watcher._home() / "pids" / f"{pid}.json").exists())
        receipt = watcher._read(replacement_session / "exit.json")
        self.assertEqual("replacement evidence", receipt["stderr_tail"])
        self.assertTrue(receipt["stderr_complete"])
        self.assertFalse(hostruntime.is_alive(pid))

    def test_windows_boot_task_migrates_without_losing_watcher_association(self):
        from agents_live.runtime.diff import diff
        from agents_live.runtime.hosts import task_scheduler
        subscription = Subscription.create(
            scope=f"repo:{self.root}", target="agent:sample", kind="watch", trigger="src/**")
        with mock.patch.object(windowshost, "cli_executable_path", return_value=Path("agents-live.exe")):
            desired = windowshost.WindowsHost().render(subscription)
        data = json.loads(desired.rendered)
        legacy = list(data["argv"])
        legacy[4] = "watch-loop"
        task = {"name": "Subscription-" + desired.key, "command": legacy[0],
                "arguments": task_scheduler.argument_string(legacy[1:]),
                "working_dir": data["root"]}
        with mock.patch.object(task_scheduler, "registered_tasks", return_value=[task]):
            operations = diff((desired,), windowshost.WindowsTriggerStore().list())
        self.assertEqual(["remove-trigger", "install-trigger"],
                         [item.kind for item in operations if item.kind.endswith("trigger")])
        markers = windowshost._process_markers(desired.watcher_argv)
        self.assertEqual(desired.key, markers["key"])
        self.assertEqual(desired.fingerprint, markers["fingerprint"])
        task["arguments"] = task_scheduler.argument_string(data["argv"][1:])
        with mock.patch.object(task_scheduler, "registered_tasks", return_value=[task]):
            self.assertEqual([], [item for item in diff(
                (desired,), windowshost.WindowsTriggerStore().list()) if item.kind.endswith("trigger")])

    def test_abrupt_exit_survives_launching_process_and_preserves_bounded_stderr(self):
        from agents_live.runtime import watcher
        marker = self.root / "session.txt"
        synthetic = (
            "import os, sys, time\n"
            "from tests.host_safety import native_guard\n"
            "with native_guard():\n"
            " time.sleep(0.5)\n"
            " os.write(2, b'x' * 131072 + b'causal stderr tail')\n"
            " os._exit(7)\n")
        launcher = (
            "import sys\n"
            "from pathlib import Path\n"
            "from agents_live.runtime import watcher\n"
            "from agents_live.runtime.hosts import system\n"
            f"session = watcher.prepare([sys.executable, '-c', {synthetic!r}], "
            f"cwd={str(self.root)!r}, key='synthetic')\n"
            "code = 'import sys; from pathlib import Path; "
            "from tests.host_safety import native_guard; "
            "from agents_live.runtime import watcher; "
            "guard = native_guard(); guard.__enter__(); "
            "watcher.supervise(Path(sys.argv[1]))'\n"
            "observer = system.spawn_detached([sys.executable, '-c', code, str(session)])\n"
            f"Path({str(marker)!r}).write_text(str(session), encoding='utf-8')\n")
        environment = {**os.environ, "PYTHONPATH": os.pathsep.join(
            (str(REPOSITORY), str(REPOSITORY / "src")))}
        launched = subprocess.run([sys.executable, "-c", launcher],
                                  env=environment, capture_output=True, timeout=15)
        self.assertEqual(0, launched.returncode, launched.stderr)
        session = Path(marker.read_text(encoding="utf-8"))
        self._wait(lambda: any(row.get("status") == "exited" for row in self._records()))
        row = next(row for row in self._records() if row["status"] == "exited")
        self.assertEqual(7, row["exit_code"])
        self.assertEqual("unexpected_exit", row["stop_reason"])
        self.assertTrue(row["stderr_tail"].endswith("causal stderr tail"))
        self.assertLessEqual(len(row["stderr_tail"]), watcher.STDERR_LIMIT)
        self.assertEqual(131072 + len(b"causal stderr tail"), row["stderr_bytes"])
        self.assertTrue(row["stderr_truncated"])
        self.assertTrue(row["stderr_complete"])
        self.assertEqual("error", row["level"])
        self.assertTrue(row["runtime_version"])
        with qlog.duckdb.connect(":memory:") as connection:
            qlog.build_view(connection, [str(item) for item in obs.files(
                paths.repo_state_dir(self.root) / "logs")])
            self.assertEqual((7, "unexpected_exit", True), connection.sql(
                "SELECT exit_code, stop_reason, stderr_truncated FROM log "
                "WHERE phase = 'watcher' AND status = 'exited'").fetchall()[0])
        self.assertTrue((session / "exit.json").is_file())
        nicegui = mock.MagicMock()
        nicegui.app.get.side_effect = lambda _path: lambda function: function
        nicegui.ui.refreshable.side_effect = lambda function: function
        with mock.patch.dict(sys.modules, {"nicegui": nicegui}):
            dashboard = importlib.import_module("agents_live.cli.scripts.dashboard")
        with mock.patch.object(dashboard, "REPO_ROOT", self.root):
            snapshot = dashboard.api_timing(since="1h")
        self.assertEqual("ok", snapshot["status"])
        self.assertEqual(7, snapshot["watchers"][0]["exit_code"])
        self.assertEqual("unexpected_exit", snapshot["watchers"][0]["stop_reason"])

    def test_forced_exit_has_persisted_convergence_reason_and_stderr(self):
        from agents_live.runtime import watcher
        source = "import os, time; os.write(2, b'before forced stop'); time.sleep(30)"
        session = watcher.prepare([sys.executable, "-c", source],
                                  cwd=self.root, key="synthetic")
        observer = threading.Thread(target=watcher.supervise, args=(session,))
        observer.start()
        reference = self._reference(session)
        try:
            self._wait(lambda: (session / "stderr.txt").exists()
                       and "before forced stop" in (session / "stderr.txt").read_text())
            watcher.stop(reference, reason="watch expression changed", operation="maintenance")
            hostruntime.terminate(reference.pid, grace_s=0.1)
        finally:
            if hostruntime.is_alive(reference.pid):
                hostruntime.terminate(reference.pid, grace_s=0.1)
            observer.join(timeout=15)
        self.assertFalse(observer.is_alive())
        exits = [row for row in self._records() if row["status"] == "exited"]
        self.assertEqual(1, len(exits))
        self.assertEqual("watch expression changed", exits[0]["stop_reason"])
        self.assertEqual("maintenance", exits[0]["operation"])
        self.assertEqual("before forced stop", exits[0]["stderr_tail"])
        self.assertIsInstance(exits[0]["exit_code"], int)
        self.assertNotEqual(0, exits[0]["exit_code"])
        self.assertEqual("info", exits[0]["level"])

    def test_maintenance_replaces_alive_but_not_watching_owner_and_records_every_stop(self):
        from agents_live.runtime import watcher
        self.skill("watch-work", [
            'agents-live.selector: "fake"', 'agents-live.watch: "src/** debounce 1ms"'])
        (self.root / "src").mkdir()
        identifier = agent.load("watch-work", root=self.root).identifier
        repos.ensure_registered(self.root)
        state.replace(self.root, {identifier})
        host = runtime.current()
        self.assertFalse(lifecycle.converge().failed)
        original = host.supervisor.owned("watcher")[0]
        session = watcher.prepare(["synthetic-watch"], cwd=self.root, key=original.key)
        identity = {"pid": original.pid, "created_at": original.created_at,
                    "session": str(session), "key": original.key,
                    "started": time.monotonic() - 1440}
        watcher._write(session / "child.json", identity)
        watcher._write(watcher._home() / "pids" / f"{original.pid}.json", identity)
        watcher._write(session / "progress.json", {
            "pid": original.pid, "phase": "poll", "at": time.monotonic() - 1440})
        next_pid = original.pid + 1

        def replacement(argv, **kwargs):
            process = ProcessRef(next_pid, time.time(), "synthetic", "watcher",
                                 kwargs["key"], kwargs["fingerprint"])
            host.supervisor.processes[process.key] = process
            return process

        with (
            mock.patch.object(host.supervisor, "watcher_health", side_effect=lambda ref:
                              watcher.health(ref) if ref.pid == original.pid else "watching"),
            mock.patch.object(host.supervisor, "spawn_detached", side_effect=replacement),
        ):
            self.assertTrue(host.supervisor.alive(original))
            self.assertEqual("not-watching", watcher.health(original))
            self.assertEqual(0, internal._maintain(dry_run=False))
            self.assertNotIn(original, host.supervisor.owned("watcher"))
            self.assertEqual(next_pid, host.supervisor.owned("watcher")[0].pid)
            # A recovered functioning owner is kept on the next maintenance pass.
            self.assertEqual(0, internal._maintain(dry_run=False))
            stops = [row for row in self._records() if row["status"] == "stopping"]
            self.assertEqual(1, len(stops))
            self.assertEqual("watcher is not watching", stops[0]["stop_reason"])
            self.assertEqual("maintenance", stops[0]["operation"])
            state.replace(self.root, set())
            self.assertEqual(0, internal._maintain(dry_run=False))
        reasons = {row["stop_reason"] for row in self._records() if row["status"] == "stopping"}
        self.assertEqual({"watcher is not watching", "watcher is not desired"}, reasons)
        self.assertEqual([], host.supervisor.owned("watcher"))

    def test_loop_progress_not_marker_controls_health(self):
        from agents_live.runtime import watcher
        self.skill("progress-work", [
            'agents-live.selector: "fake"', 'agents-live.watch: "src/** debounce 1ms"'])
        (self.root / "src").mkdir()
        session = watcher.prepare(["synthetic-watch"], cwd=self.root, key="synthetic")
        reference = ProcessRef(os.getpid(), hostruntime.process_start_time(os.getpid()),
                               "python", "watcher", key="synthetic")
        identity = {"pid": reference.pid, "created_at": reference.created_at,
                    "session": str(session), "key": reference.key, "started": time.monotonic() - 60}
        watcher._write(session / "child.json", identity)
        watcher._write(watcher._home() / "pids" / f"{reference.pid}.json", identity)
        self.assertEqual("not-watching", watcher.health(reference))
        observed = []

        class Source:
            def start(self):
                pass
            def poll(self, timeout):
                observed.append(watcher.health(reference))
                self.timeout = timeout
                return []
            def stop(self):
                pass

        source = Source()
        with (
            mock.patch.dict(os.environ, {watcher.SESSION_ENV: str(session)}),
            mock.patch.object(runtime.current(), "change_source", return_value=source),
            mock.patch.object(internal, "_runtime_is_current", side_effect=(True, False)),
            mock.patch.object(internal, "_restart_watcher"),
        ):
            self.assertEqual(0, internal._watch(argparse.Namespace(
                name="progress-work", watch_expression=None)))
        self.assertEqual(["watching"], observed)
        self.assertEqual(watcher.POLL_SECONDS, source.timeout)
        self.assertEqual("not-watching", watcher.health(reference))

    def test_native_reboot_routes_observe_exits_without_becoming_watcher_owners(self):
        from agents_live.cli.main import main as cli_main
        from agents_live.runtime import watcher
        subscription = Subscription.create(
            scope=f"repo:{self.root}", target="agent:sample", kind="watch", trigger="src/**")
        posix = PosixHost().render(subscription)
        self.assertIn("watch-supervise", shlex.split(posix.rendered))
        self.assertIn("watch-loop", posix.watcher_argv)
        with mock.patch.object(windowshost, "cli_executable_path", return_value=Path("agents-live.exe")):
            windows = windowshost.WindowsHost().render(subscription)
        self.assertIn("watch-supervise", json.loads(windows.rendered)["argv"])
        self.assertEqual(windows.fingerprint, windowshost._process_markers(
            windows.watcher_argv)["fingerprint"])
        from agents_live.runtime.hosts import processes
        self.assertIsNone(processes._watcher_name(json.loads(windows.rendered)["argv"][1:]))
        target = str(self.root / "selected-runtime" / "selected-command")
        unrelated = str(self.root / "unrelated-runtime" / "path-command")
        posix_tokens = shlex.split(posix.rendered)
        posix_argv = posix_tokens[posix_tokens.index("&&") + 1:-1]
        for argv in (posix_argv, json.loads(windows.rendered)["argv"]):
            with self.subTest(argv=argv):
                command = [target, *argv[1:]]
                observed = []

                def observe(session):
                    observed.append(watcher._read(session / "request.json"))
                    return 0

                with (
                    mock.patch.object(sys, "argv", [target]),
                    mock.patch.object(internal.shutil, "which", return_value=unrelated),
                    mock.patch.object(watcher, "supervise", side_effect=observe),
                ):
                    self.assertEqual(0, cli_main(command[1:]))
                self.assertEqual(1, len(observed))
                request = observed[0]
                self.assertEqual(
                    [target, "--repo", str(self.root), "internal", "watch-loop",
                     "--metadata", artifacts.encode(artifacts.InvocationMetadata(
                         subscription.key, subscription.scope, subscription.target)), "sample"],
                    request["argv"])
                self.assertEqual(subscription.key, request["key"])
                self.assertEqual("sample", request["agent"])
                self.assertEqual(str(self.root), request["repository"])
                self.assertEqual(str(self.root), request["cwd"])

    def test_watch_source_failure_is_captured_through_the_real_loop_entry(self):
        from agents_live.runtime import watcher
        self.skill("failed-watch", [
            'agents-live.selector: "fake"', 'agents-live.watch: "src/**"'])
        (self.root / "src").mkdir()
        code = (
            "import argparse, sys\n"
            "from tests.host_safety import native_guard\n"
            "from agents_live import runtime\n"
            "from agents_live.runtime.hosts.memory import MemoryHost\n"
            "from agents_live.runtime.hosts.filesystem import WatchFailed\n"
            "from agents_live.cli.commands import internal\n"
            "class Source:\n"
            " def start(self): pass\n"
            " def poll(self, timeout): raise WatchFailed('synthetic change stream ended')\n"
            " def stop(self): pass\n"
            "class Host(MemoryHost):\n"
            " def change_source(self, roots): return Source()\n"
            "with native_guard():\n"
            " runtime.configure(Host())\n"
            " sys.exit(internal._watch(argparse.Namespace("
            "name='failed-watch', watch_expression=None)))\n")
        with mock.patch.dict(os.environ, {"PYTHONPATH": os.pathsep.join(
            (str(REPOSITORY), str(REPOSITORY / "src")))}):
            session = watcher.prepare([sys.executable, "-c", code], cwd=self.root)
            self.assertEqual(1, watcher.supervise(session))
        row = next(row for row in self._records() if row["status"] == "exited")
        self.assertEqual(1, row["exit_code"])
        self.assertEqual("watch_failed", row["stop_reason"])
        self.assertIn("synthetic change stream ended", row["stderr_tail"])
        self.assertTrue(row["stderr_complete"])
        identifier = agent.load("failed-watch", root=self.root).identifier
        self.assertEqual(identifier, row["agent_name"])
        starts = [row for row in self._records() if row["phase"] == "watcher" and row["status"] == "start"]
        self.assertEqual(starts[0]["run_id"], row["run_id"])
        self.assertTrue(any(row["status"] == "exited" for row in obs.load([
            paths.repo_state_dir(self.root) / "logs" / f"{identifier}.jsonl"])))

    def test_interpreter_progress_covers_its_launcher_and_rejects_stale_or_damaged_progress(self):
        from agents_live.runtime import watcher
        session = watcher.prepare(["synthetic-watch"], cwd=self.root, key="synthetic")
        launcher = ProcessRef(1000, 1, "synthetic-launcher", "watcher", key="synthetic")
        identity = {"pid": launcher.pid, "created_at": 1,
                    "session": str(session), "key": launcher.key,
                    "started": time.monotonic() - 60}
        watcher._write(session / "child.json", identity)
        watcher._write(watcher._home() / "pids" / "1000.json", identity)
        with mock.patch.dict(os.environ, {watcher.SESSION_ENV: str(session)}):
            watcher.progress("poll")
        interpreter = ProcessRef(os.getpid(), hostruntime.process_start_time(os.getpid()),
                                 "python", "watcher", key="synthetic")
        self.assertEqual("watching", watcher.health(interpreter))
        self.assertEqual("watching", watcher.health(launcher))
        watcher.stop(launcher, reason="duplicate watcher", operation="maintenance")
        self.assertEqual("duplicate watcher", watcher._read(session / "stop.json")["stop_reason"])
        watcher._write(session / "progress.json", {
            "pid": interpreter.pid, "phase": "poll", "at": time.monotonic() - 1440})
        self.assertEqual("not-watching", watcher.health(launcher))
        watcher._write(session / "progress.json", {"at": ["damaged"]})
        self.assertEqual("not-watching", watcher.health(interpreter))
        with mock.patch.object(hostruntime, "process_start_token", return_value=-1):
            self.assertEqual("unverified", watcher.health(interpreter))

    def test_child_descendants_cannot_leave_stderr_reader_or_processes_alive_after_exit(self):
        from agents_live.runtime import watcher
        pid_path = self.root / "descendant.pid"
        code = (
            "import os, subprocess, sys\n"
            "from pathlib import Path\n"
            "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
            f"Path({str(pid_path)!r}).write_text(str(child.pid), encoding='ascii')\n"
            "os.write(2, b'parent exit evidence')\n"
            "os._exit(7)\n")
        session = watcher.prepare([sys.executable, "-c", code], cwd=self.root)
        self.assertEqual(7, watcher.supervise(session))
        descendant = int(pid_path.read_text(encoding="ascii"))
        self.assertFalse(hostruntime.is_alive(descendant))
        row = next(row for row in self._records() if row["status"] == "exited")
        self.assertEqual("parent exit evidence", row["stderr_tail"])
        self.assertTrue(row["stderr_complete"])
        self.assertEqual("", row["capture_error"])

    def test_recovered_watcher_is_rechecked_before_a_prepared_stop(self):
        from agents_live.runtime import convergence, handoff
        subscription = Subscription.create(scope=f"repo:{self.root}",
            target="agent:synthetic", kind="watch", trigger="src/**")
        host = runtime.current()
        self.assertFalse(convergence.converge((subscription,)).failed)
        owner = host.supervisor.owned("watcher")[0]
        with mock.patch.object(host.supervisor, "watcher_health", return_value="not-watching"):
            prepared = convergence.plan((subscription,))
        self.assertIn("stop-watcher", [operation.kind for operation in prepared.operations])
        with handoff.gate(operation="maintenance"):
            result = convergence.commit(prepared)
        self.assertFalse(result.failed)
        self.assertIn(owner, host.supervisor.owned("watcher"))
        self.assertIn("stop not needed: watcher recovered", [operation.detail for operation in result.done])

    def test_busy_nonwatching_tree_is_protected_until_the_run_finishes(self):
        from agents_live.runtime import convergence, handoff
        subscription = Subscription.create(scope=f"repo:{self.root}",
            target="agent:synthetic", kind="watch", trigger="src/**")
        host = runtime.current()
        self.assertFalse(convergence.converge((subscription,)).failed)
        owner = host.supervisor.owned("watcher")[0]
        prepared = convergence.plan(())
        lock = paths.repo_state_dir(self.root) / "locks" / "synthetic.lock"
        lock.parent.mkdir(parents=True)
        lock.write_text(json.dumps({"pid": owner.pid}), encoding="ascii")
        with (
            mock.patch.object(handoff, "pid_exists", return_value=True),
            mock.patch.object(host.supervisor, "watcher_health", return_value="not-watching"),
            handoff.gate(operation="maintenance"),
        ):
            result = convergence.commit(prepared)
            self.assertFalse(result.failed)
            self.assertIn(owner, host.supervisor.owned("watcher"))
            self.assertEqual("deferred", self._records()[-1]["status"])
            lock.unlink()
            result = convergence.commit(prepared)
            self.assertFalse(result.failed)
            self.assertEqual([], host.supervisor.owned("watcher"))
        self.assertEqual("stopping", self._records()[-1]["status"])

    def test_unexplained_zero_exit_is_not_healthy_and_retention_preserves_active_observation(self):
        from agents_live.runtime import watcher
        from agents_live.obs import retention
        session = watcher.prepare([sys.executable, "-c", "import os; os._exit(0)"],
                                  cwd=self.root)
        self.assertEqual(0, watcher.supervise(session))
        row = next(row for row in self._records() if row["status"] == "exited")
        self.assertEqual(0, row["exit_code"])
        self.assertEqual("unexpected_exit", row["stop_reason"])
        self.assertEqual("", row["stderr_tail"])
        self.assertEqual("error", row["level"])
        active = watcher.prepare(["synthetic-active"], cwd=self.root)
        os.utime(session / "exit.json", (1, 1))
        result = retention.maintain_host()
        self.assertEqual(1, result.removed_run_artifacts)
        self.assertFalse(session.exists())
        self.assertTrue(active.exists())


class TestRunTimingObservability(TempRepository):
    def setUp(self) -> None:
        super().setUp()
        self.enterContext(isolated_host(self.root))
        bundle = self.skill("timed-work", [
            'agents-live.selector: "none"',
            'agents-live.schedule: "* * * * *"',
            'agents-live.post-processor: "record.py"',
        ])
        (bundle / "record.py").write_text("print('done')\n", encoding="utf-8")
        self.identifier = agent.load("timed-work", root=self.root).identifier
        state.replace(self.root, {self.identifier})
        self.runner = mock.Mock()
        self.runner.run_child.return_value = ChildResult(("processor",), 0, "done", "")

    def test_successful_locks_and_run_events_have_timing_and_loaded_identity(self):
        from agents_live import __version__
        from agents_live.runtime import handoff

        with handoff.gate(operation="synthetic-maintenance", run_id="holder"):
            # Hold well past the 0.02s assertion: Windows time.monotonic()
            # advances in ticks of about 16ms.
            time.sleep(0.05)
        outcome = dispatch(Firing(self.identifier, str(self.root), "clock"),
                           runner=self.runner)
        self.assertEqual("success", outcome.status)
        records = obs.load(obs.files(paths.host_logs_dir()))
        released = [row for row in records if row["phase"] == "lock"
                    and row["status"] == "released"]
        self.assertTrue(released, "successful acquisitions must emit lock timings")
        holder = next(row for row in released if row["run_id"] == "holder")
        self.assertEqual("synthetic-maintenance", holder["operation"])
        self.assertGreaterEqual(holder["lock_hold_s"], 0.02)
        self.assertGreaterEqual(holder["lock_wait_s"], 0)
        owned = [row for row in released if row["run_id"] == outcome.run_id]
        self.assertEqual({"runtime-launch-gate", "agent-run", "dispatch-budget"},
                         {row["lock_kind"] for row in owned})
        runs = obs.load(obs.files(paths.repo_state_dir(self.root) / "logs"))
        terminal = next(row for row in runs if row["phase"] == "done")
        self.assertGreaterEqual(terminal["gate_wait_s"], 0)
        self.assertIsNotNone(terminal["planned_at"])
        self.assertIsNotNone(terminal["actual_start_at"])
        self.assertGreaterEqual(terminal["launch_lag_s"], 0)
        for row in [*released, *runs]:
            self.assertEqual(__version__, row["runtime_version"])
            self.assertTrue(row["runtime_generation"])

    def test_clock_contention_wait_and_skip_are_queryable_without_double_counting(self):
        from agents_live.runtime import handoff

        holder = hostruntime.exclusive_lock(
            paths.state_home() / "activation.lock", kind="runtime-launch-gate",
            operation="synthetic-maintenance")
        holder.__enter__()
        before_wait = time.time()
        releaser = threading.Timer(0.08, lambda: holder.__exit__(None, None, None))
        releaser.start()
        try:
            outcome = dispatch(Firing(self.identifier, str(self.root), "clock"),
                               runner=self.runner)
        finally:
            releaser.join()
        self.assertEqual("success", outcome.status)
        budget_timestamps = json.loads(
            (paths.repo_state_dir(self.root) / "dispatch-budget.json").read_text(encoding="utf-8"))
        self.assertGreaterEqual(budget_timestamps[-1], before_wait + 0.07)
        state.clear(self.root, self.identifier)
        skipped = dispatch(Firing(self.identifier, str(self.root), "clock"),
                           runner=self.runner)
        self.assertEqual("skipped", skipped.status)
        with qlog.duckdb.connect(":memory:") as con:
            qlog.build_view(con, qlog.all_log_globs())
            waited = con.sql(
                "SELECT gate_wait_s, fire_status FROM log "
                "WHERE run_id = ? AND phase = 'done'", params=[outcome.run_id]
            ).fetchall()[0]
            self.assertGreaterEqual(waited[0], 0.07)
            self.assertEqual("launched", waited[1])
            summary = con.sql(
                "SELECT operation, max(lock_hold_s), quantile_cont(lock_hold_s, .95) "
                "FROM log WHERE phase = 'lock' AND ts >= now() - INTERVAL 1 HOUR "
                "GROUP BY operation"
            ).fetchall()
            self.assertTrue(summary)
            self.assertEqual(("skipped", "not-started"), con.sql(
                "SELECT fire_status, message FROM log "
                "WHERE run_id = ? AND phase = 'firing'", params=[skipped.run_id]
            ).fetchall()[0])

    def test_known_clock_intent_reports_missed_slots_and_stops_at_withdrawal(self):
        from agents_live.obs import clock

        baseline = datetime.now(timezone.utc).replace(second=0, microsecond=0) - timedelta(minutes=10)
        repos.ensure_registered(self.root)
        with mock.patch.object(clock, "now", return_value=baseline):
            self.assertFalse(lifecycle.converge().failed)
        outcome = dispatch(Firing(self.identifier, str(self.root), "clock"),
                           runner=self.runner, now=baseline + timedelta(minutes=2, seconds=20))
        self.assertEqual("success", outcome.status)
        with mock.patch.object(clock, "now", return_value=baseline + timedelta(minutes=4)):
            self.assertFalse(lifecycle.converge(removals={self.root: {self.identifier}}).failed)
        with mock.patch.object(clock, "now", return_value=baseline + timedelta(minutes=10)), qlog.duckdb.connect(":memory:") as con:
            qlog.build_view(con, qlog.all_log_globs(), repositories=[str(self.root)],
                            sql="SELECT * FROM clock_fires")
            rows = con.sql(
                "SELECT epoch(planned_at), fire_status FROM clock_fires ORDER BY planned_at"
            ).fetchall()
            self.assertEqual([
                (baseline.timestamp(), "missed"),
                ((baseline + timedelta(minutes=1)).timestamp(), "missed"),
                ((baseline + timedelta(minutes=2)).timestamp(), "launched"),
                ((baseline + timedelta(minutes=3)).timestamp(), "missed"),
            ], rows)
            self.assertGreaterEqual(con.sql(
                "SELECT launch_lag_s FROM clock_fires WHERE fire_status = 'launched'"
            ).fetchall()[0][0], 20)
            self.assertEqual(1, con.sql(
                "SELECT count(*) FROM clock_fires WHERE run_id = ?", params=[outcome.run_id]
            ).fetchall()[0][0])
            self.assertEqual([], con.sql(
                "SELECT * FROM clock_fires WHERE planned_at < ?", params=[baseline]
            ).fetchall())

    def test_received_clock_fire_is_not_missed_and_other_repositories_are_not_audited(self):
        from agents_live.obs import clock

        baseline = datetime.now(timezone.utc).replace(second=0, microsecond=0) - timedelta(minutes=10)
        repos.ensure_registered(self.root)
        with mock.patch.object(clock, "now", return_value=baseline):
            self.assertFalse(lifecycle.converge().failed)
        log = paths.repo_state_dir(self.root) / "logs" / f"{self.identifier}.jsonl"
        obs.record(log, obs.create(
            "clock-arrival", "received", repository=str(self.root),
            agent=self.identifier, run_id="waiting", origin="clock",
            attributes=(("planned_at", baseline.isoformat()),),
        ))
        with mock.patch.object(clock, "now", return_value=baseline + timedelta(minutes=3)), qlog.duckdb.connect(":memory:") as con:
            qlog.build_view(con, qlog.all_log_globs(), repositories=[str(self.root)],
                            sql="SELECT * FROM clock_fires")
            self.assertEqual([("received",)], con.sql(
                "SELECT fire_status FROM clock_fires"
            ).fetchall())
        with mock.patch.object(clock, "now", return_value=baseline + timedelta(minutes=5)), qlog.duckdb.connect(":memory:") as con:
            qlog.build_view(con, qlog.all_log_globs(), repositories=[str(self.root / "another-repository")],
                            sql="SELECT * FROM clock_fires")
            self.assertEqual(0, con.sql(
                "SELECT count(*) FROM clock_fires WHERE fire_status = 'missed'"
            ).fetchall()[0][0])

    def test_dashboard_timing_uses_public_query_projection_and_loaded_identity(self):
        nicegui = mock.MagicMock()
        nicegui.app.get.side_effect = lambda _path: lambda function: function
        nicegui.ui.refreshable.side_effect = lambda function: function
        with mock.patch.dict(sys.modules, {"nicegui": nicegui}):
            dashboard = importlib.import_module("agents_live.cli.scripts.dashboard")
        outcome = dispatch(Firing(self.identifier, str(self.root), "manual"),
                           runner=self.runner)
        with mock.patch.object(dashboard, "REPO_ROOT", self.root):
            snapshot = dashboard.api_timing(since="1h")
        self.assertEqual("ok", snapshot["status"])
        row = next(row for row in snapshot["agents"] if row["agent_name"] == self.identifier)
        self.assertEqual(1, row["fires"])
        self.assertGreaterEqual(row["p95_gate_wait_s"], 0)
        self.assertTrue(row["runtime_version"])
        self.assertTrue(row["runtime_generation"])
        self.assertEqual(1, next(row for row in snapshot["locks"]
                                if row["lock_kind"] == "agent-run")["acquisitions"])
        self.assertEqual("success", outcome.status)

    def test_dashboard_timing_includes_current_clock_tick_but_explicit_until_is_exclusive(self):
        nicegui = mock.MagicMock()
        nicegui.app.get.side_effect = lambda _path: lambda function: function
        nicegui.ui.refreshable.side_effect = lambda function: function
        with mock.patch.dict(sys.modules, {"nicegui": nicegui}):
            dashboard = importlib.import_module("agents_live.cli.scripts.dashboard")
        tick = datetime.now(timezone.utc)
        lower = (tick - timedelta(hours=1)).isoformat()
        with (
            mock.patch.object(obs.events, "datetime", wraps=datetime) as event_clock,
            mock.patch.object(dashboard, "datetime", wraps=datetime) as report_clock,
            mock.patch.object(dashboard, "REPO_ROOT", self.root),
        ):
            event_clock.now.return_value = tick
            report_clock.now.return_value = tick
            outcome = dispatch(Firing(self.identifier, str(self.root), "manual"),
                               runner=self.runner)
            snapshot = dashboard.api_timing(since=lower)
            self.assertEqual("success", outcome.status)
            self.assertEqual("ok", snapshot["status"])
            self.assertEqual([(self.identifier, 1)],
                             [(row["agent_name"], row["fires"]) for row in snapshot["agents"]])
            self.assertEqual(1, next(row for row in snapshot["locks"]
                                    if row["lock_kind"] == "agent-run")["acquisitions"])
            bounded = dashboard.api_timing(since=lower, until=tick.isoformat())
            self.assertEqual("ok", bounded["status"])
            self.assertEqual([], bounded["agents"])
            self.assertEqual([], bounded["locks"])

    def test_other_lock_owners_and_telemetry_failures_preserve_lock_semantics(self):
        from agents_live.cli.commands import lock as lock_command
        from agents_live.obs import timing
        from agents_live.runtime import handoff

        repos.ensure_registered(self.root)
        with crontasks.lock():
            pass
        install_root = self.root / "synthetic-installation"
        deploy.generation.build(
            "1.2.3", root=install_root,
            populate=lambda directory: directory.mkdir(parents=True),
            validate=lambda _directory: None,
        )
        with mock.patch.dict(os.environ, {"AGENTS_LIVE_RUN_ID": "processor-run",
                                         "AGENTS_LIVE_AGENT_ID": self.identifier}):
            code = lock_command.main([str(self.root / "resource.lock"), "--",
                                      sys.executable, "-c", "print('locked')"])
        self.assertEqual(0, code)
        rows = obs.load(obs.files(paths.host_logs_dir()))
        releases = [row for row in rows if row["phase"] == "lock" and row["status"] == "released"]
        self.assertTrue({"registry", "crontab", "deployment", "command-lock"} <=
                        {row["lock_kind"] for row in releases})
        command = next(row for row in releases if row["lock_kind"] == "command-lock")
        self.assertEqual("processor-run", command["run_id"])
        self.assertEqual(self.identifier, command["agent_name"])
        self.assertEqual("lock-command", command["operation"])
        with mock.patch.object(timing, "record", side_effect=OSError("synthetic telemetry failure")):
            with self.assertRaisesRegex(ValueError, "synthetic body failure"), handoff.gate():
                raise ValueError("synthetic body failure")
        with handoff.gate():
            pass
        self.assertEqual("success", dispatch(
            Firing(self.identifier, str(self.root), "manual"), runner=self.runner).status)

    def test_late_native_arrival_keeps_skip_policy_and_identifies_previous_due_minute(self):
        definition = self.root / "Agents" / "timed-work" / "SKILL.md"
        definition.write_text(definition.read_text(encoding="utf-8").replace(
            '"* * * * *"', '"0 9 * * *"'), encoding="utf-8")
        instant = datetime.now().astimezone().replace(hour=9, minute=1, second=20, microsecond=0)
        outcome = dispatch(Firing(self.identifier, str(self.root), "clock"),
                           runner=self.runner, now=instant)
        self.assertEqual("skipped", outcome.status)
        self.runner.run_child.assert_not_called()
        terminal = next(row for row in obs.load(obs.files(
            paths.repo_state_dir(self.root) / "logs")) if row["phase"] == "firing")
        self.assertEqual(instant.replace(minute=0, second=0).isoformat(), terminal["planned_at"])
        self.assertEqual("previous-due-minute", terminal["planned_source"])
        self.assertEqual("not-due", terminal["message"])
        self.assertIsNone(terminal["actual_start_at"])

    def test_clock_due_check_reads_the_local_wall_clock_whatever_zone_now_carries(self):
        """Native triggers fire on the local wall clock, so the due check
        reads the same clock even when the instant arrives in another zone (#609)."""
        definition = self.root / "Agents" / "timed-work" / "SKILL.md"
        definition.write_text(definition.read_text(encoding="utf-8").replace(
            '"* * * * *"', '"0 9 * * *"'), encoding="utf-8")
        local = datetime.now().astimezone().replace(hour=9, minute=0, second=5, microsecond=0)
        offset = local.utcoffset()
        for shift, due in ((timedelta(hours=3), True), (timedelta(hours=-1), False)):
            with self.subTest(shift=shift):
                self.runner.run_child.reset_mock()
                # Local 09:00 seen from a zone 3 hours ahead reads 12:00 there;
                # local 10:00 seen from a zone 1 hour behind reads 09:00 there.
                instant = local if due else local + timedelta(hours=1)
                outcome = dispatch(
                    Firing(self.identifier, str(self.root), "clock"), runner=self.runner,
                    now=instant.astimezone(timezone(offset + shift)))
                self.assertEqual("success" if due else "skipped", outcome.status)
                self.assertEqual(due, self.runner.run_child.called)

    def test_damaged_history_and_changed_timezone_do_not_invent_missed_fires(self):
        from agents_live.obs import clock

        baseline = datetime.now(timezone.utc).replace(second=0, microsecond=0) - timedelta(minutes=10)
        repos.ensure_registered(self.root)
        with mock.patch.object(clock, "now", return_value=baseline):
            self.assertFalse(lifecycle.converge().failed)
        log = paths.repo_state_dir(self.root) / "logs" / "damaged.jsonl"
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text("not a JSON event\n", encoding="utf-8")
        with mock.patch.object(clock, "now", return_value=baseline + timedelta(minutes=5)), qlog.duckdb.connect(":memory:") as con:
            qlog.build_view(con, qlog.all_log_globs(), repositories=[str(self.root)],
                            sql="SELECT * FROM clock_fires")
            self.assertEqual(("unavailable",), con.sql(
                "SELECT status FROM clock_coverage").fetchall()[0])
            self.assertEqual(0, con.sql(
                "SELECT count(*) FROM clock_fires WHERE fire_status = 'missed'").fetchall()[0][0])
        log.unlink()
        with mock.patch.object(clock, "timezone_signature", return_value="synthetic-changed-timezone"), qlog.duckdb.connect(":memory:") as con:
            qlog.build_view(con, qlog.all_log_globs(), repositories=[str(self.root)],
                            sql="SELECT * FROM clock_fires")
            self.assertEqual(("partial",), con.sql(
                "SELECT status FROM clock_coverage").fetchall()[0])
            self.assertEqual(0, con.sql(
                "SELECT count(*) FROM clock_fires WHERE fire_status = 'missed'").fetchall()[0][0])

    def test_loaded_generation_survives_selection_change_in_run_and_pipeline_events(self):
        source = REPOSITORY / "src" / "agents_live"
        install_root = self.root / "synthetic-installation"
        generation = deploy.generation.build(
            "1.2.3", root=install_root,
            populate=lambda directory: shutil.copytree(
                source, directory / "lib" / "agents_live",
                ignore=shutil.ignore_patterns("__pycache__")),
            validate=lambda _directory: None,
        )
        code = """
import json
from pathlib import Path
from agents_live import deploy, obs, paths
from agents_live.pipeline.server import PipelineMcp
first = obs.create('run', 'start', repository='fixture', agent='fixture', run_id='identity-run', origin='manual')
root = deploy.layout.installation_root()
other = deploy.generation.build('2.0.0', root=root,
    populate=lambda directory: directory.mkdir(parents=True),
    validate=lambda directory: None)
deploy.generation.activate(other, root=root)
last = obs.create('run', 'success', repository='fixture', agent='fixture', run_id='identity-run', origin='manual')
journal = paths.state_home() / 'pipeline.jsonl'
pipeline = PipelineMcp(agent_log=journal, run_id='identity-run')
pipeline.seed([('/fixture', 1)])
entries = obs.load([journal])
print(json.dumps({
    'first': [first.runtime_version, first.runtime_generation],
    'last': [last.runtime_version, last.runtime_generation],
    'selected': deploy.pointer.read(deploy.layout.current_path(root)).generation,
    'journal': [[row['runtime_version'], row['runtime_generation']] for row in entries],
}))
"""
        completed = subprocess.run(
            [sys.executable, "-c", code], cwd=self.root,
            env={**os.environ, "PYTHONPATH": str(generation.path / "lib"),
                 deploy.layout.ENV_INSTALL_ROOT: str(install_root)},
            capture_output=True, text=True, timeout=30)
        self.assertEqual(0, completed.returncode, completed.stderr)
        payload = json.loads(completed.stdout)
        self.assertEqual("2.0.0", payload["selected"])
        self.assertEqual(payload["first"], payload["last"])
        self.assertEqual("1.2.3", payload["last"][1])
        self.assertTrue(payload["journal"])
        self.assertTrue(all(row == payload["first"] for row in payload["journal"]))

    def test_lock_measurement_construction_failure_cannot_orphan_agent_or_budget_locks(self):
        from agents_live.obs import timing

        with mock.patch.object(timing, "Hold", side_effect=RuntimeError("synthetic measurement failure")):
            outcome = dispatch(Firing(self.identifier, str(self.root), "manual"),
                               runner=self.runner)
        self.assertEqual("success", outcome.status)
        self.assertEqual([], list((paths.repo_state_dir(self.root) / "locks").glob("*.lock")))
        self.assertFalse((paths.repo_state_dir(self.root) / "dispatch-budget.json.lock").exists())
        self.assertEqual("success", dispatch(Firing(self.identifier, str(self.root), "manual"),
                                            runner=self.runner).status)

    def test_partial_convergence_closes_known_clock_interval_and_public_sql_reads_it(self):
        from agents_live.obs import clock

        baseline = datetime.now(timezone.utc).replace(second=0, microsecond=0) - timedelta(minutes=10)
        repos.ensure_registered(self.root)
        with mock.patch.object(clock, "now", return_value=baseline):
            self.assertFalse(lifecycle.converge().failed)
        store = runtime.current().trigger_store
        store.clear()
        with mock.patch.object(clock, "now", return_value=baseline + timedelta(minutes=2)), \
                mock.patch.object(store, "install", side_effect=OSError("synthetic partial convergence")):
            self.assertTrue(lifecycle.converge().failed)
        with mock.patch.object(clock, "now", return_value=baseline + timedelta(minutes=6)):
            self.assertFalse(lifecycle.converge().failed)
        sql = ("SELECT epoch(planned_at) AS planned, fire_status FROM clock_fires "
               f"WHERE planned_at < to_timestamp({(baseline + timedelta(minutes=8)).timestamp()}) "
               "ORDER BY planned_at")
        argv = ["--repo", str(self.root), "logs", "--sql", sql, "--format", "jsonl"]
        completed = subprocess.run(
            [sys.executable, "-c",
             f"from agents_live.cli import main; raise SystemExit(main({argv!r}))"],
            cwd=self.root, capture_output=True, text=True, timeout=60)
        self.assertEqual(0, completed.returncode, completed.stderr)
        rows = [json.loads(line) for line in completed.stdout.splitlines()]
        self.assertEqual([
            {"planned": (baseline + timedelta(minutes=minute)).timestamp(), "fire_status": "missed"}
            for minute in (0, 1, 6, 7)
        ], rows)

    def test_unknown_planned_minute_keeps_terminal_outcome(self):
        definition = self.root / "Agents" / "timed-work" / "SKILL.md"
        definition.write_text(definition.read_text(encoding="utf-8").replace(
            '"* * * * *"', '"@reboot"'), encoding="utf-8")
        outcome = dispatch(Firing(self.identifier, str(self.root), "clock"),
                           runner=self.runner)
        self.assertEqual("skipped", outcome.status)
        with qlog.duckdb.connect(":memory:") as con:
            qlog.build_view(con, qlog.all_log_globs(), sql="SELECT * FROM clock_fires")
            self.assertEqual([(outcome.run_id, "skipped", "not-due", True, True)], con.sql(
                "SELECT run_id, fire_status, message, planned_at IS NULL, "
                "observed_at IS NOT NULL FROM clock_fires").fetchall())

    def test_idle_pause_reads_acquire_no_locks_but_real_pause_is_measured(self):
        from agents_live.runtime import handoff
        for _ in range(100):
            self.assertFalse(handoff.paused())
        self.assertEqual([], [row for row in obs.load(obs.files(paths.host_logs_dir()))
                              if row["phase"] == "lock"])
        with handoff.pause_watchers():
            for _ in range(100):
                self.assertTrue(handoff.paused())
            with self.assertRaises(hostruntime.LockBusy):
                with handoff.pause_watchers():
                    pass
        self.assertFalse(handoff.paused())
        rows = [row for row in obs.load(obs.files(paths.host_logs_dir()))
                if row["phase"] == "lock"]
        self.assertEqual(["acquired", "released"], [row["status"] for row in rows])
        self.assertEqual({"watcher-pause"}, {row["lock_kind"] for row in rows})

    def test_clock_projection_is_lazy_and_schedule_candidates_bound_large_history(self):
        from agents_live.obs import clock
        from agents_live.runtime.grammars import Schedule
        endpoint = datetime(2026, 10, 1, tzinfo=timezone.utc)
        baseline = endpoint - timedelta(days=60)
        log = paths.host_logs_dir() / "clock-schedules.jsonl"
        for index in range(10):
            event = obs.create("clock-schedule", "observed", repository=str(self.root),
                agent=f"daily-{index}", run_id="synthetic-intent", origin="clock",
                attributes=(("schedules", ["@daily"]),
                            ("schedule_timezone", clock.timezone_signature())))
            obs.record(log, replace(event, timestamp=baseline.isoformat()))
        original = Schedule.matches
        calls = []
        def counted(schedule, moment):
            calls.append(moment)
            return original(schedule, moment)
        with (
            mock.patch.object(clock, "now", return_value=endpoint + timedelta(minutes=2)),
            mock.patch.object(clock, "expected", wraps=clock.expected) as projection,
            mock.patch.object(Schedule, "matches", counted),
            qlog.duckdb.connect(":memory:") as con,
        ):
            qlog.build_view(con, qlog.all_log_globs(), repositories=[str(self.root)],
                            sql="SELECT 'clock_fires' FROM log")
            self.assertEqual((10,), con.sql("SELECT count(*) FROM log").fetchall()[0])
            projection.assert_not_called()
        sql = ('WITH slots AS (SELECT * FROM "clock_fires") '
               "SELECT count(*) FROM slots WHERE fire_status = 'missed'")
        with (
            mock.patch.object(clock, "now", return_value=endpoint + timedelta(minutes=2)),
            mock.patch.object(Schedule, "matches", counted),
            qlog.duckdb.connect(":memory:") as con,
        ):
            qlog.build_view(con, qlog.all_log_globs(), repositories=[str(self.root)], sql=sql)
            self.assertEqual((600,), con.sql(sql).fetchall()[0])
            self.assertLessEqual(len(calls), 10 * 60 * 2)
        calls.clear()
        sql = "SELECT epoch(planned_at) FROM query_table('clock_fires')"
        with (
            mock.patch.object(clock, "now", return_value=endpoint + timedelta(minutes=2)),
            mock.patch.object(Schedule, "matches", counted),
            qlog.duckdb.connect(":memory:") as con,
        ):
            qlog.build_view(con, qlog.all_log_globs(), repositories=[str(self.root)],
                            since=(endpoint - timedelta(days=1)).isoformat(),
                            until=endpoint.isoformat(), sql=sql)
            rows = con.sql(sql).fetchall()
            self.assertEqual(10, len(rows))
            self.assertTrue(all((endpoint - timedelta(days=1)).timestamp()
                                <= row[0] < endpoint.timestamp() for row in rows))
            self.assertLessEqual(len(calls), 20)
        with (
            mock.patch.object(clock, "expected", side_effect=AssertionError("coverage projected slots")),
            qlog.duckdb.connect(":memory:") as con,
        ):
            qlog.build_view(con, qlog.all_log_globs(), repositories=[str(self.root)],
                            sql="SELECT * FROM clock_coverage")
            self.assertEqual(("retained",), con.sql("SELECT status FROM clock_coverage").fetchall()[0])
        nicegui = mock.MagicMock()
        nicegui.app.get.side_effect = lambda _path: lambda function: function
        nicegui.ui.refreshable.side_effect = lambda function: function
        with mock.patch.dict(sys.modules, {"nicegui": nicegui}):
            dashboard = importlib.import_module("agents_live.cli.scripts.dashboard")
        calls.clear()
        with (
            mock.patch.object(dashboard, "REPO_ROOT", self.root),
            mock.patch.object(clock, "now", return_value=endpoint + timedelta(minutes=2)),
            mock.patch.object(Schedule, "matches", counted),
        ):
            snapshot = dashboard.api_timing(
                since=(endpoint - timedelta(days=1)).isoformat(), until=endpoint.isoformat())
        self.assertEqual("ok", snapshot["status"])
        self.assertEqual(10, sum(row["fires"] for row in snapshot["clock"]))
        self.assertLessEqual(len(calls), 20)

    def test_pause_cleanup_waits_for_concurrent_reader_and_surfaces_persistent_failure(self):
        from agents_live.runtime import handoff
        marker = paths.state_home() / "activation-paused.json"
        original = Path.unlink
        attempts = []
        def transient(location, *args, **kwargs):
            if location == marker:
                attempts.append(location)
                if len(attempts) < 3:
                    raise PermissionError("synthetic concurrent reader")
            return original(location, *args, **kwargs)
        with mock.patch.object(Path, "unlink", transient):
            with handoff.pause_watchers():
                self.assertTrue(handoff.paused())
        self.assertEqual(3, len(attempts))
        self.assertFalse(handoff.paused())
        with (
            mock.patch.object(Path, "unlink", side_effect=PermissionError("persistent hold")),
            mock.patch.object(handoff, "monotonic", side_effect=[0, 3]),
        ):
            with self.assertRaisesRegex(PermissionError, "persistent hold"):
                with handoff.pause_watchers():
                    pass
        marker.unlink()
        if os.name == "nt":
            reader = None
            closer = None
            try:
                with handoff.pause_watchers():
                    reader = marker.open("r", encoding="utf-8")
                    closer = threading.Thread(target=lambda: (time.sleep(0.1), reader.close()))
                    closer.start()
                closer.join(timeout=5)
                self.assertFalse(closer.is_alive())
                self.assertFalse(handoff.paused())
            finally:
                if reader is not None:
                    reader.close()
                if closer is not None:
                    closer.join(timeout=5)

    def test_pause_owner_crash_releases_state_without_losing_acquisition_evidence(self):
        from agents_live.runtime import handoff
        code = (
            "import time\n"
            "from tests.host_safety import native_guard\n"
            "from agents_live.runtime import handoff\n"
            "with native_guard(), handoff.pause_watchers(): time.sleep(20)\n")
        process = subprocess.Popen([sys.executable, "-c", code],
            env={**os.environ, "PYTHONPATH": os.pathsep.join(
                (str(REPOSITORY), str(REPOSITORY / "src")))},
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        try:
            deadline = time.monotonic() + 10
            while not handoff.paused() and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertTrue(handoff.paused())
            with self.assertRaises(hostruntime.LockBusy):
                with handoff.pause_watchers():
                    pass
        finally:
            process.kill()
            process.communicate(timeout=10)
        self.assertFalse(handoff.paused())
        with handoff.pause_watchers():
            self.assertTrue(handoff.paused())
            with mock.patch.object(hostruntime, "process_start_token", return_value=None):
                with self.assertRaisesRegex(OSError, "cannot verify"):
                    handoff.paused()
        rows = [row for row in obs.load(obs.files(paths.host_logs_dir()))
                if row["phase"] == "lock"]
        self.assertEqual(2, sum(row["status"] == "acquired" for row in rows))
        self.assertEqual(1, sum(row["status"] == "released" for row in rows))
        self.assertFalse(handoff.paused())

    def test_clock_window_keeps_retained_intent_dst_folds_and_half_hour_transition(self):
        import struct
        from zoneinfo import ZoneInfo
        from agents_live.obs import clock
        spring = datetime(2026, 3, 8, 7, tzinfo=timezone.utc)
        autumn = datetime(2026, 11, 1, 6, tzinfo=timezone.utc)
        header = b"TZif\0" + b"\0" * 15 + struct.pack(">6l", 0, 0, 0, 2, 2, 4)
        tzif = (header + struct.pack(">2l", int(spring.timestamp()), int(autumn.timestamp()))
                + b"\x01\x00" + struct.pack(">lbb", -5 * 3600, 0, 0)
                + struct.pack(">lbb", -4 * 3600, 1, 2) + b"S\0D\0")
        zone = ZoneInfo.from_file(io.BytesIO(tzif), key="synthetic-dst")
        signature = clock.timezone_signature()
        def slots(expression, start, end, observations=None):
            snapshots = observations or [
                ((start - timedelta(days=60)).isoformat(), "fixture", "calendar",
                 [expression], "synthetic", "unmanaged", signature)]
            return [row[2] for row in clock.expected(
                snapshots, until=end + timedelta(seconds=clock.MISFIRE_GRACE_S),
                since=start, before=end, local_timezone=zone)]
        self.assertEqual([], slots("30 2 * * *",
            spring - timedelta(hours=3), spring + timedelta(hours=3)))
        self.assertEqual([autumn - timedelta(minutes=30), autumn + timedelta(minutes=30)],
            slots("30 1 * * *", autumn - timedelta(hours=2), autumn + timedelta(hours=2)))
        start = autumn - timedelta(hours=2)
        observations = [
            ((start - timedelta(days=60)).isoformat(), "fixture", "calendar",
             ["30 1 * * *"], "synthetic", "unmanaged", signature),
            ((autumn + timedelta(minutes=15)).isoformat(), "fixture", "calendar",
             None, "synthetic", "unmanaged", signature)]
        self.assertEqual([autumn - timedelta(minutes=30)],
                         slots("30 1 * * *", start, autumn + timedelta(hours=2), observations))
        self.assertEqual([], slots("30 1 * * *", start, autumn + timedelta(hours=2),
            [(autumn.isoformat(), "fixture", "calendar", ["30 1 * * *"],
              "synthetic", "unmanaged", "changed-zone")]))
        # A transition in the middle of a UTC hour repeats half an hour.
        transition = datetime(2026, 4, 4, 15, 30, tzinfo=timezone.utc)
        header = b"TZif\0" + b"\0" * 15 + struct.pack(">6l", 0, 0, 0, 1, 2, 4)
        half_hour = (header + struct.pack(">l", int(transition.timestamp())) + b"\x01"
            + struct.pack(">lbb", 11 * 3600, 0, 0)
            + struct.pack(">lbb", 10 * 3600 + 1800, 0, 2) + b"A\0B\0")
        zone = ZoneInfo.from_file(io.BytesIO(half_hour), key="synthetic-half-hour")
        self.assertEqual([transition - timedelta(minutes=15), transition + timedelta(minutes=15)],
                         slots("15 2 * * *", transition - timedelta(hours=1),
                               transition + timedelta(hours=1)))


class TestRunsRecordWhatTheySpent(TempRepository):
    def test_native_invalid_usage_remains_unknown(self) -> None:
        for provider in ("claude", "codex"):
            for value in (None, True, -1, float("nan"), float("inf"), "invalid"):
                with self.subTest(provider=provider, value=value):
                    usage = {"input_tokens": 17, "output_tokens": value}
                    payload = (
                        {"result": "done", "usage": usage, "total_cost_usd": value}
                        if provider == "claude" else
                        {"type": "turn.completed", "usage": usage}
                    )
                    completion = providers.get(provider).parse(
                        RawOutput(1, json.dumps(payload), "failed"))
                    actual = dict(completion.usage)
                    self.assertEqual("17", actual["input_tokens"])
                    self.assertIsNone(actual.get("output_tokens"))
                    self.assertIsNone(actual.get("list_cost_usd"))

    def test_copilot_partial_and_malformed_checkpoints_keep_known_values(self) -> None:
        for invalid in (None, True, -1, "NaN", "Infinity", "broken", {}):
            with self.subTest(invalid=invalid):
                events = [
                    {"type": "session.usage_checkpoint", "data": {
                        "totalNanoAiu": 1000000000,
                        "tokenDetails": {"input": {"tokenCount": 17}},
                    }},
                    {"type": "session.shutdown", "data": {
                        "totalNanoAiu": invalid,
                        "tokenDetails": {"output": {"tokenCount": invalid}},
                    }},
                ]
                completion = providers.get("copilot").parse(RawOutput(
                    1, "\n".join(json.dumps(event) for event in events), "failed"))
                actual = dict(completion.usage)
                self.assertEqual("17", actual["input_tokens"])
                self.assertEqual("0.01", actual["list_cost_usd"])
                self.assertNotIn("output_tokens", actual)

    def test_public_sql_filters_duration_from_event_attributes(self) -> None:
        directory = paths.repo_state_dir(self.root) / "logs"
        log = directory / "timed.jsonl"
        for run_id, attributes in (
            ("timed", (("duration_s", 7.5), ("attempt", 2),
                       ("model_called", True), ("transcript_state", "disabled"),
                       ("attempts", [{"attempt": 1, "usage": [["list_cost_usd", "0.1"]]}]))),
            ("unknown", ()),
        ):
            obs.record(log, obs.create(
                "run", "success", repository=str(self.root), agent="timer",
                run_id=run_id, origin="manual", attributes=attributes))
        with qlog.duckdb.connect(":memory:") as con:
            qlog.build_view(con, [str(log)])
            rows = con.sql(
                "SELECT run_id, duration_s FROM log WHERE duration_s > 5"
            ).fetchall()
            self.assertEqual([("timed", 7.5)], rows)
            self.assertEqual((2, True, "disabled"), con.sql(
                "SELECT attempt, model_called, transcript_state FROM log "
                "WHERE run_id = 'timed'"
            ).fetchall()[0])
            self.assertIsNone(con.sql(
                "SELECT duration_s FROM log WHERE run_id = 'unknown'"
            ).fetchall()[0][0])

    def test_copilot_shutdown_preserves_disjoint_token_counters(self) -> None:
        summary = {"totalNanoAiu": 22715200000, "tokenDetails": {
            "input": {"tokenCount": 44564},
            "cache_read": {"tokenCount": 40448},
            "cache_write": {"tokenCount": 0},
            "output": {"tokenCount": 7042},
        }}
        stream = "\n".join(json.dumps(event) for event in [
            {"type": "assistant.message", "data": {"content": "done"}},
            {"type": "session.usage_checkpoint", "data": summary},
            {"type": "session.shutdown", "data": summary},
        ])
        usage = dict(providers.get("copilot").parse(RawOutput(0, stream, "")).usage)
        self.assertEqual("0.227152", usage["list_cost_usd"])
        self.assertEqual("44564", usage["input_tokens"])
        self.assertEqual("40448", usage["cache_read_input_tokens"])
        self.assertEqual("0", usage["cache_creation_input_tokens"])
        self.assertEqual("7042", usage["output_tokens"])

    """The provider meters the work; nothing else can.

    Across 47,810 records on a live host, none carried usage, so both
    cost columns and the totals line had never shown a number. The figure
    was being printed on stdout and discarded.
    """

    FOOTER = (
        "\x1b[32mChanges\x1b[0m    +0 -0\n"
        "AI Credits 22.7 (1m 5s)\n"
        "Tokens     \u2191 85.0k (40.4k cached) \u2022 \u2193 7.0k (1.2k reasoning)\n"
        "Resume     copilot --resume=785fa91c\n"
    )

    def test_the_copilot_footer_is_recorded_as_usage(self) -> None:
        completion = providers.get("copilot").parse(
            RawOutput(0, '{"done": true}\n' + self.FOOTER, ""))
        usage = dict(completion.usage)
        self.assertEqual("22.7", usage["ai_credits"])
        self.assertEqual("0.227", usage["list_cost_usd"])
        self.assertEqual("85.0k", usage["input_tokens"])
        self.assertEqual("40.4k", usage["cached_tokens"])
        self.assertEqual("7.0k", usage["output_tokens"])

    def test_copilot_list_cost_uses_exact_decimal_arithmetic(self) -> None:
        completion = providers.get("copilot").parse(RawOutput(
            0, "AI Credits 57.7\n", "",
        ))
        self.assertEqual("0.577", dict(completion.usage)["list_cost_usd"])

    def test_output_without_a_footer_reports_no_usage(self) -> None:
        completion = providers.get("copilot").parse(
            RawOutput(0, '{"done": true}\n', ""))
        self.assertEqual((), completion.usage)

    def test_copilot_json_stream_preserves_answer_and_exact_cost(self) -> None:
        launch = providers.get("copilot").prepare(
            ResolvedSpec(
                "cost", "prompt", "write", (), (), (), "copilot", None, None),
            Request(),
        )
        self.assertIn("--output-format", launch.argv)
        # A terminal is what wraps a long event across lines, and every
        # figure below arrives on one.
        self.assertFalse(launch.use_pty)
        stream = "\n".join([
            "warning emitted before the JSON stream",
            json.dumps({
                "type": "assistant.message",
                "data": {
                    "phase": "final_answer",
                    "content": '{"done": true}',
                },
            }),
            json.dumps({
                "type": "assistant.message",
                "data": {"content": "Later unqualified message."},
            }),
            json.dumps({
                "type": "session.usage_checkpoint",
                "data": {"totalNanoAiu": 15110175000},
            }),
            json.dumps({
                "type": "result",
                "exitCode": 0,
                "usage": {"sessionDurationMs": 1234},
            }),
        ])
        completion = providers.get("copilot").parse(RawOutput(0, stream, ""))
        self.assertEqual('{"done": true}', completion.text)
        self.assertEqual({
            "ai_credits": "15.110175",
            "list_cost_usd": "0.15110175",
        }, dict(completion.usage))

    def test_copilot_json_accepts_the_last_answer_without_a_phase(self) -> None:
        stream = "\n".join([
            json.dumps({
                "type": "assistant.message",
                "data": {"content": '{"draft": true}'},
            }),
            json.dumps({
                "type": "assistant.message",
                "data": {"content": "  "},
            }),
            json.dumps({
                "type": "assistant.message",
                "data": {"content": '{"ok": true}'},
            }),
            json.dumps({
                "type": "assistant.message",
                "data": {
                    "content": "The task is complete.",
                    "toolRequests": [{"name": "task_complete"}],
                },
            }),
            json.dumps({
                "type": "session.task_complete",
                "data": {"summary": "Completed with valid JSON."},
            }),
            json.dumps({
                "type": "session.usage_checkpoint",
                "data": {"totalNanoAiu": 2500000000},
            }),
        ])
        completion = providers.get("copilot").parse(RawOutput(0, stream, ""))
        self.assertEqual('{"ok": true}', completion.text)
        self.assertEqual("2.5", dict(completion.usage)["ai_credits"])

    def test_copilot_json_keeps_answer_accompanying_task_completion(self) -> None:
        stream = "\n".join(json.dumps(event) for event in [
            {"type": "assistant.message", "data": {
                "content": '{"marker":"acceptance"}',
                "toolRequests": [{"name": "task_complete"}],
            }},
            {"type": "session.task_complete", "data": {
                "summary": "Replied with the requested JSON object.",
            }},
        ])
        completion = providers.get("copilot").parse(RawOutput(0, stream, ""))
        self.assertEqual('{"marker":"acceptance"}', completion.text)

    def test_copilot_json_keeps_commentary_answer_that_completes_the_task(
        self,
    ) -> None:
        stream = "\n".join(json.dumps(event) for event in [
            {"type": "assistant.message", "data": {
                "phase": "commentary", "content": "Calling the second tool.",
                "toolRequests": [{"name": "lookup"}],
            }},
            {"type": "assistant.message", "data": {
                "phase": "commentary", "content": '{"count": 2}',
                "toolRequests": [{"name": "task_complete"}],
            }},
            {"type": "session.task_complete", "data": {
                "summary": "Returned the count.", "success": True,
            }},
        ])
        completion = providers.get("copilot").parse(RawOutput(0, stream, ""))
        self.assertEqual('{"count": 2}', completion.text)

    def test_copilot_json_uses_final_checkpoint_and_task_summary_fallback(
        self,
    ) -> None:
        stream = "\n".join([
            json.dumps({
                "type": "session.usage_checkpoint",
                "data": {"totalNanoAiu": 1000000000},
            }),
            "{malformed final event",
            json.dumps({
                "type": "assistant.message",
                "data": {
                    "phase": "analysis",
                    "content": "Intermediate reasoning.",
                },
            }),
            json.dumps({
                "type": "session.task_complete",
                "data": {"summary": "Completed from task summary.", "success": True},
            }),
            json.dumps({
                "type": "session.usage_checkpoint",
                "data": {"totalNanoAiu": 2500000000},
            }),
        ])
        completion = providers.get("copilot").parse(RawOutput(0, stream, ""))
        self.assertEqual("Completed from task summary.", completion.text)
        self.assertEqual("2.5", dict(completion.usage)["ai_credits"])

    def test_claude_preserves_provider_reported_list_cost(self) -> None:
        completion = providers.get("claude").parse(RawOutput(
            0,
            json.dumps({
                "result": "done",
                "usage": {"input_tokens": 100},
                "total_cost_usd": 0.42,
            }),
            "",
        ))
        self.assertEqual("0.42", dict(completion.usage)["list_cost_usd"])

    def test_the_dashboard_reads_only_normalized_list_cost(self) -> None:
        dashboard = self._dashboard()
        self.assertEqual(0.227, dashboard._entry_cost_usd(
            {"usage": [["ai_credits", "22.7"], ["list_cost_usd", "0.227"]]}))
        self.assertIsNone(dashboard._entry_cost_usd(
            {"usage": [["ai_credits", "22.7"]]}))
        self.assertIsNone(dashboard._entry_cost_usd({"usage": []}))

    def test_a_recorded_run_reaches_the_column(self) -> None:
        directory = paths.repo_state_dir(self.root) / "logs"
        directory.mkdir(parents=True, exist_ok=True)
        obs.record(directory / "spender-1234567890.jsonl", obs.create(
            "done", "ok", repository=str(self.root),
            agent="spender-1234567890", run_id="run-1", origin="manual",
            usage=(
                ("ai_credits", "22.7"),
                ("list_cost_usd", "0.227"),
            )))
        dashboard = self._dashboard()
        with mock.patch.object(dashboard, "LOGS_DIR", directory):
            costs = dashboard.cost_index()
        self.assertEqual((0.227, 0.227), costs["spender-1234567890"])
        self.assertEqual(
            ("0.23", "0.23"),
            dashboard.agent_cost("spender-1234567890", costs))

    def test_legacy_display_name_history_reaches_the_canonical_row(self) -> None:
        directory = paths.repo_state_dir(self.root) / "logs"
        directory.mkdir(parents=True, exist_ok=True)
        obs.record(directory / "legacy-agent.jsonl", obs.create(
            "done", "ok", repository=str(self.root),
            agent="legacy-agent", run_id="run-1", origin="manual",
            usage=(("list_cost_usd", "0.25"),)))
        dashboard = self._dashboard()
        agents = [{
            "name": "legacy-agent",
            "identifier": "legacy-agent-1234567890",
        }]
        with mock.patch.object(dashboard, "LOGS_DIR", directory):
            runs, costs = dashboard._scan(dashboard._history_aliases(agents))
        self.assertEqual(
            "ok", runs["legacy-agent-1234567890"][2])
        self.assertEqual(
            (0.25, 0.25), costs["legacy-agent-1234567890"])

    def test_unchanged_dashboard_logs_are_not_reparsed(self) -> None:
        directory = paths.repo_state_dir(self.root) / "logs"
        directory.mkdir(parents=True, exist_ok=True)
        obs.record(directory / "cached-agent.jsonl", obs.create(
            "done", "ok", repository=str(self.root),
            agent="cached-agent-1234567890", run_id="run-1",
            origin="manual"))
        dashboard = self._dashboard()
        with (
            mock.patch.object(dashboard, "LOGS_DIR", directory),
            mock.patch.object(
                dashboard.obs, "load",
                side_effect=dashboard.obs.load) as load,
        ):
            dashboard._scan()
            dashboard._scan()
        self.assertEqual(1, load.call_count)

    def test_dashboard_reloads_only_the_history_file_that_changed(self) -> None:
        directory = paths.repo_state_dir(self.root) / "logs"
        directory.mkdir(parents=True, exist_ok=True)
        first, second = directory / "first.jsonl", directory / "second.jsonl"
        for path, name in ((first, "first"), (second, "second")):
            obs.record(path, obs.create(
                "done", "ok", repository=str(self.root), agent=name,
                run_id=f"{name}-initial", origin="manual",
                usage=(("list_cost_usd", "0.10"),)))
        dashboard = self._dashboard()
        with (
            mock.patch.object(dashboard, "LOGS_DIR", directory),
            mock.patch.object(
                dashboard.obs, "load", side_effect=dashboard.obs.load) as load,
        ):
            dashboard._scan()
            load.reset_mock()
            obs.record(first, obs.create(
                "done", "error", repository=str(self.root), agent="first",
                run_id="first-new", origin="manual",
                usage=(("list_cost_usd", "0.20"),)))
            runs, costs = dashboard._scan()
        self.assertEqual([(first,)], [call.args[0] for call in load.call_args_list])
        self.assertEqual("error", runs["first"][2])
        self.assertAlmostEqual(0.30, costs["first"][0])
        self.assertEqual((0.10, 0.10), costs["second"])

    def test_dashboard_detects_same_size_history_rewrite_with_preserved_mtime(self) -> None:
        directory = paths.repo_state_dir(self.root) / "logs"
        directory.mkdir(parents=True, exist_ok=True)
        log = directory / "changed.jsonl"
        event = {
            "log_schema": 5, "ts": datetime.now(timezone.utc).isoformat(),
            "agent_name": "changed", "phase": "done", "status": "ok",
            "usage": {"list_cost_usd": "0.10"},
        }
        log.write_text(json.dumps(event) + "\n", encoding="utf-8")
        dashboard = self._dashboard()
        self.assertEqual((0.10, 0.10), dashboard._scan(logs_dir=directory)[1]["changed"])
        original = log.stat()
        # NTFS stamps ChangeTime from the system clock, which advances in
        # ticks of up to about 16ms; a rewrite inside the first write's tick
        # is indistinguishable, so let the clock move first.
        time.sleep(0.05)
        event["usage"]["list_cost_usd"] = "0.20"
        log.write_text(json.dumps(event) + "\n", encoding="utf-8")
        os.utime(log, ns=(original.st_atime_ns, original.st_mtime_ns))
        self.assertEqual(original.st_size, log.stat().st_size)
        self.assertEqual(original.st_mtime_ns, log.stat().st_mtime_ns)
        self.assertEqual((0.20, 0.20), dashboard._scan(logs_dir=directory)[1]["changed"])

    def test_dashboard_surfaces_lost_access_to_cached_history(self) -> None:
        directory = paths.repo_state_dir(self.root) / "logs"
        directory.mkdir(parents=True, exist_ok=True)
        log = directory / "cached.jsonl"
        obs.record(log, obs.create(
            "done", "ok", repository=str(self.root), agent="cached",
            run_id="run-1", origin="manual"))
        dashboard = self._dashboard()
        dashboard._scan(logs_dir=directory)
        original_open = Path.open

        def denied(path, *args, **kwargs):
            if path == log:
                raise PermissionError("synthetic read denial")
            return original_open(path, *args, **kwargs)

        with mock.patch.object(Path, "open", denied):
            with self.assertRaisesRegex(PermissionError, "synthetic read denial"):
                dashboard._scan(logs_dir=directory)

    def test_dashboard_tracks_partial_appends_rotation_and_expiry(self) -> None:
        directory = paths.repo_state_dir(self.root) / "logs"
        directory.mkdir(parents=True, exist_ok=True)
        archive = directory / "archive"
        archive.mkdir()
        active = directory / "active.jsonl"
        now = datetime.now(timezone.utc)
        success = {
            "log_schema": 5, "ts": (now - timedelta(minutes=2)).isoformat(),
            "agent_name": "legacy", "phase": "done", "status": "ok",
            "usage": {"list_cost_usd": "0.10"},
        }
        failure = {
            **success, "ts": (now - timedelta(minutes=1)).isoformat(),
            "agent_name": "canonical", "status": "error",
            "usage": {"list_cost_usd": "0.20"},
        }
        failure_text = json.dumps(failure)
        active.write_text(json.dumps(success) + "\n" + failure_text[:-2], encoding="utf-8")
        aliases = {"legacy": "canonical", "canonical": "canonical"}
        dashboard = self._dashboard()
        runs, costs, failures = dashboard._history_scan(aliases, directory)
        self.assertEqual("ok", runs["canonical"][2])
        self.assertEqual((0.10, 0.10), costs["canonical"])
        self.assertEqual({}, failures)
        with active.open("a", encoding="utf-8") as stream:
            stream.write(failure_text[-2:] + "\n")
        runs, costs, failures = dashboard._history_scan(aliases, directory)
        self.assertEqual("error", runs["canonical"][2])
        self.assertAlmostEqual(0.30, costs["canonical"][0])
        self.assertEqual({"canonical": 1}, failures)
        active.rename(archive / "old.jsonl")
        newer = {
            **success, "ts": now.isoformat(), "agent_name": "canonical",
            "usage": {"list_cost_usd": "0.40"},
        }
        active.write_text(json.dumps(newer) + "\n", encoding="utf-8")
        runs, costs, failures = dashboard._history_scan(aliases, directory)
        self.assertEqual("ok", runs["canonical"][2])
        self.assertAlmostEqual(0.70, costs["canonical"][0])
        self.assertEqual({}, failures)
        (archive / "old.jsonl").unlink()
        active.write_text(json.dumps(failure) + "\n", encoding="utf-8")
        runs, costs, failures = dashboard._history_scan(aliases, directory)
        self.assertEqual("error", runs["canonical"][2])
        self.assertEqual((0.20, 0.20), costs["canonical"])
        self.assertEqual({"canonical": 1}, failures)

    def test_dashboard_reports_log_read_failures_as_unavailable(self) -> None:
        self.skill("sample", ['agents-live.selector: "fake/echo"'])
        repos._add(str(self.root))
        directory = paths.repo_state_dir(self.root) / "logs"
        directory.mkdir(parents=True, exist_ok=True)
        log = directory / "sample.jsonl"
        log.write_text("{}\n", encoding="utf-8")
        original_read = Path.read_text

        def denied(path, *args, **kwargs):
            if path == log:
                raise PermissionError("synthetic read denial")
            return original_read(path, *args, **kwargs)

        dashboard = self._dashboard()
        with mock.patch.object(Path, "read_text", denied):
            snapshot = dashboard.operational_snapshot(
                settings={"repo": "All", "sort_by": "name", "descending": False})
        group = snapshot["repository_groups"][0]
        self.assertFalse(group["available"])
        self.assertEqual("unavailable", group["collection"]["state"])
        self.assertIn("synthetic read denial", group["error"])

    def test_dashboard_cost_windows_expire_without_new_log_writes(self) -> None:
        self.skill("cost-clock", ['agents-live.selector: "copilot"'])
        identifier = agent.load("cost-clock", root=self.root).identifier
        directory = paths.repo_state_dir(self.root) / "logs"
        now = datetime(2026, 8, 8, 12, tzinfo=timezone.utc)
        for run, age, amount in (
            ("recent", timedelta(hours=23), "0.10"),
            ("week-old", timedelta(days=6, hours=23), "0.20"),
        ):
            event = obs.create(
                "run", "success", repository=str(self.root),
                agent=identifier, run_id=run, origin="manual",
                usage=(("list_cost_usd", amount),))
            obs.record(
                directory / "cost-clock.jsonl",
                replace(event, timestamp=(now - age).isoformat()))

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return cls.current.astimezone(tz) if tz else cls.current

        Clock.current = now
        dashboard = self._dashboard()
        agents = [
            dashboard._agent_view_dict(row)
            for row in dashboard.agent_view.repository_agents(self.root)
        ]
        with mock.patch.object(dashboard, "datetime", Clock):
            first = dashboard._agent_rows_for(self.root, agents)[0]
            Clock.current += timedelta(hours=2)
            later = dashboard._agent_rows_for(self.root, agents)[0]

        self.assertEqual(("0.10", "0.30"),
                         (first["cost_day"], first["cost_week"]))
        self.assertEqual(("0.00", "0.10"),
                         (later["cost_day"], later["cost_week"]))

    def test_dashboard_agent_collection_never_pulls_ownership(self) -> None:
        dashboard = self._dashboard()
        with (
            mock.patch.object(dashboard, "REPO_ROOT", self.root),
            mock.patch.object(
                dashboard.agent_view, "repository_agents",
                return_value=()) as repository_agents,
        ):
            self.assertEqual([], dashboard.collect_agents())
        repository_agents.assert_called_once_with(
            self.root, ownership_rate_limit_secs=10**9)

    def test_dashboard_totals_unrounded_list_cost(self) -> None:
        dashboard = self._dashboard()
        rows = [
            {
                "cost_day": "0.04",
                "cost_week": "0.04",
                "cost_day_value": 0.04,
                "cost_week_value": 0.04,
            }
            for _ in range(10)
        ]
        self.assertEqual(("0.40", "0.40"), dashboard._cost_totals(rows))

    def _dashboard(self):
        nicegui = mock.MagicMock()
        nicegui.app.get.side_effect = lambda _path: lambda function: function
        nicegui.ui.refreshable.side_effect = lambda function: function
        with mock.patch.dict(sys.modules, {"nicegui": nicegui}):
            from agents_live.cli.scripts import dashboard
        return dashboard


class TestDashboardHealthPolicy(unittest.TestCase):
    def test_beacon_is_stale_after_one_hour_of_missed_five_minute_passes(
        self,
    ) -> None:
        nicegui = mock.MagicMock()
        nicegui.app.get.side_effect = lambda _path: lambda function: function
        nicegui.ui.refreshable.side_effect = lambda function: function
        with mock.patch.dict(sys.modules, {"nicegui": nicegui}):
            from agents_live.cli.scripts import dashboard
        with tempfile.TemporaryDirectory() as temporary:
            beacon = Path(temporary) / "health.ok"
            beacon.write_text('{"watchers":0,"cron":1}', encoding="utf-8")
            with mock.patch.object(dashboard, "HEALTH_OK_PATH", beacon):
                fresh = time.time() - 59 * 60
                os.utime(beacon, (fresh, fresh))
                health = dashboard.system_health()
                self.assertEqual("degraded", health["level"])
                self.assertIn("smoketest unknown", health["text"])

                stale = time.time() - 61 * 60
                os.utime(beacon, (stale, stale))
                health = dashboard.system_health()
        self.assertEqual("stale", health["level"])
        self.assertIn("expected every five minutes", health["tip"])
        self.assertIn("unhealthy after one hour", health["tip"])


class TestDashboardActionCancellation(unittest.IsolatedAsyncioTestCase):
    async def test_repository_registration_keeps_the_event_loop_responsive(self) -> None:
        nicegui = mock.MagicMock()
        nicegui.app.get.side_effect = lambda _path: lambda function: function
        nicegui.app.post.side_effect = lambda _path: lambda function: function
        nicegui.ui.refreshable.side_effect = lambda function: function
        with isolated_host() as (root, _host), mock.patch.dict(
                sys.modules, {"nicegui": nicegui}):
            dashboard = importlib.import_module("agents_live.cli.scripts.dashboard")
            dashboard = importlib.reload(dashboard)
            other = root / "slow-repository"
            (other / "Agents").mkdir(parents=True)
            (other / ".agents-live.toml").write_text(
                '[plugins.slow-readiness]\npath = "plugin.py"\n',
                encoding="utf-8")
            (other / "plugin.py").write_text(
                "import sys\nimport time\ntime.sleep(0.3)\n"
                "def registry_file_exists(*, root=None): return True\n"
                "def load_owners(*, root=None, rate_limit_secs=60): return {}\n"
                "def set_owner(name, owner, *, root=None): pass\n"
                "def remove_owner(name, *, root=None): pass\n"
                "OWNERSHIP_REGISTRY = sys.modules[__name__]\n",
                encoding="utf-8")
            heartbeat = asyncio.Event()

            async def tick() -> None:
                await asyncio.sleep(0.01)
                heartbeat.set()

            with (
                mock.patch.object(plugins, "_sources", {}),
                mock.patch.object(ownership, "_backend_cache", None),
                mock.patch.object(ownership, "_backend_resolved", False),
                mock.patch.object(dashboard.ng_run, "io_bound",
                                  side_effect=asyncio.to_thread),
            ):
                task = asyncio.create_task(tick())
                try:
                    result = await dashboard.api_repository_mutation(
                        {"action": "add", "path": str(other)})
                    self.assertTrue(
                        heartbeat.is_set(),
                        "repository registration blocked dashboard heartbeats")
                    self.assertTrue(result["ok"], result)
                    self.assertEqual(0, result["repository"]["agent_count"])
                    self.assertEqual(
                        {"slow-repository": str(other)}, repos.load()["repos"])
                finally:
                    await task

    async def test_running_duplicate_action_is_coalesced(self) -> None:
        nicegui = mock.MagicMock()
        nicegui.app.get.side_effect = lambda _path: lambda function: function
        nicegui.ui.refreshable.side_effect = lambda function: function
        with mock.patch.dict(sys.modules, {"nicegui": nicegui}):
            from agents_live.cli.scripts import dashboard
        started = asyncio.Event()
        release = asyncio.Event()
        executions = 0

        async def execute(_request):
            nonlocal executions
            executions += 1
            started.set()
            await release.wait()
            return 0

        dashboard._ACTION_QUEUE.clear()
        dashboard._PENDING_ACTIONS.clear()
        dashboard._ACTION_WORKER = None
        dashboard._ACTION_RUNNING = False
        with mock.patch.object(dashboard, "_execute_action", side_effect=execute):
            first = asyncio.create_task(dashboard.do_action(
                "Run", "run", ["--name", "sample"], agent_name="sample",
                repository="repo", repository_path="/repos/sample"))
            await started.wait()
            second = asyncio.create_task(dashboard.do_action(
                "Run", "run", ["--name", "sample"], agent_name="sample",
                repository="repo", repository_path="/repos/sample"))
            await asyncio.sleep(0)
            release.set()
            self.assertEqual([0, 0], await asyncio.gather(first, second))
        self.assertEqual(1, executions)

    async def test_health_check_finishes_with_modern_maintenance(self) -> None:
        nicegui = mock.MagicMock()
        nicegui.app.get.side_effect = lambda _path: lambda function: function
        nicegui.ui.refreshable.side_effect = lambda function: function
        with mock.patch.dict(sys.modules, {"nicegui": nicegui}):
            from agents_live.cli.scripts import dashboard
        actions: list[tuple[str, str, list[str]]] = []
        markers: list[str] = []

        async def run_action(
            label: str,
            script: str,
            args: list[str],
            **_kwargs,
        ) -> int:
            actions.append((label, script, args))
            return 0

        with (
            mock.patch.object(dashboard, "do_action", side_effect=run_action),
            mock.patch.object(
                dashboard, "_smoketest_result_path", return_value=mock.Mock(
                    unlink=mock.Mock())),
            mock.patch.object(
                dashboard, "_current_smoketest_pass", return_value=True),
            mock.patch.object(dashboard, "system_health", return_value={
                "level": "ok", "tip": "healthy",
            }),
            mock.patch.object(
                dashboard, "_push_log", side_effect=markers.append),
        ):
            await dashboard.health_check()

        self.assertEqual(
            ("Health check", "internal", ["maintain"]),
            actions[-1],
        )
        self.assertNotIn(("Start", "start", ["--all"]), actions)
        self.assertEqual(
            ["Health check dashboard refresh complete"], markers)

    async def test_health_check_stops_after_smoketest_timeout(self) -> None:
        nicegui = mock.MagicMock()
        nicegui.app.get.side_effect = lambda _path: lambda function: function
        nicegui.ui.refreshable.side_effect = lambda function: function
        with mock.patch.dict(sys.modules, {"nicegui": nicegui}):
            from agents_live.cli.scripts import dashboard
        actions: list[tuple[str, str]] = []

        async def run_action(label, script, _args, **_kwargs):
            actions.append((label, script))
            return 124 if label == "Smoketest" else 0

        with (
            mock.patch.object(dashboard, "do_action", side_effect=run_action),
            mock.patch.object(
                dashboard, "_smoketest_result_path", return_value=mock.Mock(
                    unlink=mock.Mock())),
            mock.patch.object(dashboard, "_current_smoketest_pass") as verdict,
            mock.patch.object(dashboard, "_push_log") as push_log,
        ):
            await dashboard.health_check()
        self.assertEqual([
            ("Doctor", "doctor"),
            ("Smoketest", "smoketest"),
        ], actions)
        verdict.assert_not_called()
        push_log.assert_not_called()

    async def test_health_check_does_not_report_failed_maintenance(self) -> None:
        nicegui = mock.MagicMock()
        nicegui.app.get.side_effect = lambda _path: lambda function: function
        nicegui.ui.refreshable.side_effect = lambda function: function
        with mock.patch.dict(sys.modules, {"nicegui": nicegui}):
            from agents_live.cli.scripts import dashboard
        actions: list[str] = []

        async def run_action(label, _script, _args, **_kwargs):
            actions.append(label)
            return 1 if label == "Health check" else 0

        with (
            mock.patch.object(dashboard, "do_action", side_effect=run_action),
            mock.patch.object(
                dashboard, "_smoketest_result_path", return_value=mock.Mock(
                    unlink=mock.Mock())),
            mock.patch.object(
                dashboard, "_current_smoketest_pass", return_value=True),
            mock.patch.object(dashboard, "system_health") as health,
            mock.patch.object(dashboard, "_push_log") as push_log,
        ):
            await dashboard.health_check()
        self.assertEqual(["Doctor", "Smoketest", "Health check"], actions)
        health.assert_not_called()
        push_log.assert_not_called()

    async def test_shutdown_during_action_does_not_unpack_a_missing_result(
            self) -> None:
        nicegui = mock.MagicMock()
        nicegui.app.get.side_effect = lambda _path: lambda function: function
        nicegui.ui.refreshable.side_effect = lambda function: function
        with mock.patch.dict(sys.modules, {"nicegui": nicegui}):
            from agents_live.cli.scripts import dashboard
        request = dashboard._ActionRequest(
            "Run", "run", ["--name", "sample"], "sample", None,
            asyncio.get_running_loop().create_future())
        with (
            mock.patch.object(
                dashboard.ng_run, "io_bound",
                new=mock.AsyncMock(return_value=None)),
            mock.patch.object(
                dashboard, "output_log", mock.Mock(), create=True),
        ):
            with self.assertRaises(asyncio.CancelledError):
                await dashboard._execute_action(request)

    async def test_skipped_dashboard_run_is_logged_as_failure(self) -> None:
        nicegui = mock.MagicMock()
        nicegui.app.get.side_effect = lambda _path: lambda function: function
        nicegui.ui.refreshable.side_effect = lambda function: function
        with mock.patch.dict(sys.modules, {"nicegui": nicegui}):
            from agents_live.cli.scripts import dashboard
        request = dashboard._ActionRequest(
            "Run", "run", ["--name", "sample"], "sample", None,
            asyncio.get_running_loop().create_future())
        logged = mock.Mock()
        with (
            mock.patch.object(
                dashboard.ng_run, "io_bound",
                new=mock.AsyncMock(return_value=(
                    0,
                    json.dumps({
                        "ok": True,
                        "status": "skipped",
                        "run_id": "abc123",
                    }),
                    "skipped run transcript",
                ))),
            mock.patch.object(dashboard, "_log_action", logged),
            mock.patch.object(dashboard, "_refresh_views"),
            mock.patch.object(
                dashboard, "output_log", mock.Mock(), create=True),
        ):
            code = await dashboard._execute_action(request)
        self.assertEqual(-1, code)
        self.assertEqual("abc123", logged.call_args.kwargs["run_id"])
        self.assertEqual("skipped", logged.call_args.kwargs["run_status"])
        self.assertEqual(-1, logged.call_args.args[3])

    async def test_dashboard_run_parses_stdout_not_stderr(self) -> None:
        nicegui = mock.MagicMock()
        nicegui.app.get.side_effect = lambda _path: lambda function: function
        nicegui.ui.refreshable.side_effect = lambda function: function
        with mock.patch.dict(sys.modules, {"nicegui": nicegui}):
            from agents_live.cli.scripts import dashboard
        request = dashboard._ActionRequest(
            "Run", "run", ["--name", "sample"], "sample", None,
            asyncio.get_running_loop().create_future())
        logged = mock.Mock()
        stdout = json.dumps({
            "ok": True,
            "status": "success",
            "run_id": "abc123",
        })
        with (
            mock.patch.object(
                dashboard.ng_run, "io_bound",
                new=mock.AsyncMock(return_value=(
                    0, stdout, stdout + "\nlauncher warning\n"))),
            mock.patch.object(dashboard, "_log_action", logged),
            mock.patch.object(dashboard, "_refresh_views"),
            mock.patch.object(
                dashboard, "output_log", mock.Mock(), create=True),
        ):
            code = await dashboard._execute_action(request)
        self.assertEqual(0, code)
        self.assertEqual("abc123", logged.call_args.kwargs["run_id"])
        self.assertIn("launcher warning", logged.call_args.args[4])


class TestDashboardProcessIdentity(unittest.TestCase):
    def test_dashboard_list_includes_clickable_url(self) -> None:
        from agents_live.cli.scripts import dashboards

        entry = {
            "port": 8232,
            "pid": 42,
            "start_token": 100,
            "repo": "C:/repo",
            "started": "2026-08-20T19:02:20+00:00",
        }
        stdout = io.StringIO()
        with (
            mock.patch.object(dashboards, "running", return_value=[entry]),
            mock.patch.object(dashboards, "port_answers", return_value=True),
            mock.patch.object(sys, "argv", ["dashboards.py", "list"]),
            contextlib.redirect_stdout(stdout),
        ):
            code = dashboards.main()

        self.assertEqual(0, code)
        lines = stdout.getvalue().splitlines()
        self.assertIn("URL", lines[0])
        self.assertIn("http://127.0.0.1:8232", lines[1])

    def test_dashboard_stop_rejects_pid_reuse(self) -> None:
        from agents_live.cli.scripts import dashboards

        entry = {
            "port": 8232,
            "pid": 42,
            "start_token": 100,
            "repo": "C:/repo",
        }
        stdout = io.StringIO()
        with (
            mock.patch.object(dashboards, "running", return_value=[entry]),
            mock.patch.object(
                dashboards.hostruntime, "process_start_token",
                return_value=101),
            mock.patch.object(dashboards.hostruntime, "terminate") as terminate,
            mock.patch.object(dashboards, "forget") as forget,
            mock.patch.object(
                sys, "argv", ["dashboards.py", "stop", "--port", "8232"]),
            contextlib.redirect_stdout(stdout),
        ):
            code = dashboards.main()
        self.assertEqual(1, code)
        self.assertIn("process_identity_unknown", stdout.getvalue())
        terminate.assert_not_called()
        forget.assert_not_called()

    def test_dashboard_stop_terminates_matching_process(self) -> None:
        from agents_live.cli.scripts import dashboards

        entry = {
            "port": 8232,
            "pid": 42,
            "start_token": 100,
            "repo": "C:/repo",
        }
        with (
            mock.patch.object(dashboards, "running", return_value=[entry]),
            mock.patch.object(
                dashboards.hostruntime, "process_start_token",
                return_value=100),
            mock.patch.object(dashboards.hostruntime, "terminate") as terminate,
            mock.patch.object(dashboards, "forget") as forget,
            mock.patch.object(dashboards, "port_answers", return_value=False),
            mock.patch.object(
                sys, "argv", ["dashboards.py", "stop", "--port", "8232"]),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            code = dashboards.main()
        self.assertEqual(0, code)
        terminate.assert_called_once_with(42)
        forget.assert_called_once_with(8232, 42)


class TestOwnershipMovesInBothDirections(TempRepository):
    """An agent can be claimed here or assigned to another runtime."""

    def test_unregistered_lifecycle_dry_run_is_read_only(self) -> None:
        from agents_live.cli.main import main
        from agents_live.state import registry
        from tests.host_safety import isolated_host

        self.skill("preview", ['agents-live.selector: "fake"'])
        sentinel = self.root / "plugin-imported"
        (self.root / "preview_plugin.py").write_text(
            "from pathlib import Path\n"
            "Path(__file__).with_name('plugin-imported').touch()\n",
            encoding="utf-8")
        (self.root / ".agents-live.toml").write_text(
            '[plugins.preview]\npath = "preview_plugin.py"\n', encoding="utf-8")
        with isolated_host():
            registry._write({"repos": {}, "default_repo": None})
            before = registry.config_path().read_bytes()
            for command, selection in (
                ("start", ["preview"]),
                ("stop", ["preview"]),
                ("start", ["--all"]),
            ):
                with self.subTest(command=command, selection=selection):
                    output = io.StringIO()
                    with contextlib.redirect_stderr(output), contextlib.redirect_stdout(output):
                        code = main(["--repo", str(self.root), command, *selection, "--dry-run"])
                    self.assertEqual(1, code)
                    self.assertIn("repos add", output.getvalue())
                    self.assertFalse(sentinel.exists(), output.getvalue())
                    self.assertEqual(before, registry.config_path().read_bytes())
                    records = obs.load(obs.files(paths.host_logs_dir()))
                    self.assertFalse(any(record.get("operation") == "repo-register" for record in records))

    def _spec(self, *, enabled: bool = True):
        if enabled:
            (self.root / ".agents-live.toml").write_text(
                'ownership = "registry"\n', encoding="utf-8")
        self.skill("movable", [
            'agents-live.selector: "fake"',
            'agents-live.schedule: "0 8 * * *"',
        ])
        return agent.load("movable", root=self.root)

    def _run(self, argv: list[str]) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        host = MemoryHost()
        previous = runtime.current()
        runtime.configure(host)
        try:
            with (
                contextlib.redirect_stdout(out),
                contextlib.redirect_stderr(err),
                mock.patch.object(lifecycle.repos, "load", return_value={
                    "repos": {"here": str(self.root)}, "default_repo": "here"}),
            ):
                code = start.main(argv)
        finally:
            runtime.configure(previous)
        return code, out.getvalue(), err.getvalue()

    def test_transfer_refuses_before_enable_without_mutation(self) -> None:
        self._spec(enabled=False)
        with (
            mock.patch.object(start.repos, "ensure_registered") as register,
            mock.patch.object(start.ownership, "current_owner_id") as identity,
            mock.patch.object(start.ownership, "set_owner") as set_owner,
        ):
            code, _, err = self._run(
                ["--name", "movable", "--transfer-here"])
        self.assertEqual(1, code)
        self.assertIn("agents-live ownership enable", err)
        register.assert_not_called()
        identity.assert_not_called()
        set_owner.assert_not_called()
        self.assertFalse((self.root / ".agents-live.toml").exists())

    def test_a_missing_backend_refuses_instead_of_pretending(self) -> None:
        self._spec()
        with mock.patch.object(
                start.ownership, "registry_available", return_value=False):
            code, _, err = self._run(["--name", "movable", "--transfer-here"])
        self.assertEqual(1, code)
        self.assertIn(ownership.ENTRY_POINT_GROUP, err)

    def test_an_identity_that_is_not_one_is_refused(self) -> None:
        self._spec()
        with mock.patch.object(
                start.ownership, "registry_available", return_value=True):
            code, _, err = self._run(
                ["--name", "movable", "--transfer-to", "just-a-hostname"])
        self.assertEqual(2, code)
        self.assertIn("hostname/runtime/uuid", err)

    def test_claiming_assigns_this_runtime_and_starts_it_here(self) -> None:
        spec = self._spec()
        assigned: list[tuple[str, str]] = []
        with (
            mock.patch.object(start.ownership, "registry_available",
                              return_value=True),
            mock.patch.object(start.ownership, "local_only",
                              return_value=False),
            mock.patch.object(start.ownership, "set_owner",
                              side_effect=lambda n, o, **_kwargs: assigned.append((n, o))) as set_owner,
            mock.patch.object(ownership, "load_owners", return_value={}),
        ):
            code, out, _ = self._run(["--name", "movable", "--transfer-here"])
        self.assertEqual(0, code)
        self.assertEqual([("movable", ownership.current_owner_id())], assigned)
        set_owner.assert_called_once_with(
            "movable", ownership.current_owner_id(), root=self.root)
        self.assertIn("Assigned 'movable'", out)
        self.assertIn(spec.identifier, state.load(self.root).agents)

    def test_assigning_elsewhere_withdraws_it_from_this_host(self) -> None:
        spec = self._spec()
        state.replace(self.root, {spec.identifier})
        other = f"otherhost/wsl/{'b' * 32}"
        with (
            mock.patch.object(start.ownership, "registry_available",
                              return_value=True),
            mock.patch.object(start.ownership, "local_only",
                              return_value=False),
            mock.patch.object(start.ownership, "set_owner"),
            mock.patch.object(ownership, "load_owners", return_value={}),
        ):
            code, out, err = self._run(
                ["--name", "movable", "--transfer-to", other])
        self.assertEqual(0, code)
        self.assertIn("otherhost/wsl", out)
        self.assertIn("withdrawn here", err)
        self.assertNotIn(spec.identifier, state.load(self.root).agents)

    def test_transfer_names_one_agent(self) -> None:
        self._spec()
        code, _, err = self._run(["--all", "--transfer-here"])
        self.assertEqual(2, code)
        self.assertIn("--name", err)


class TestOwnershipEnablement(TempRepository):
    def _run(self, command: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with (
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            code = ownership_command.main([command])
        return code, out.getvalue(), err.getvalue()

    def test_installed_backend_does_not_enable_ownership(self) -> None:
        backend = mock.Mock()
        backend.registry_file_exists.return_value = False
        with (
            mock.patch.object(ownership, "_backend", return_value=backend),
            self.assertRaisesRegex(
                ownership.OwnershipUnavailableError,
                "agents-live ownership enable",
            ),
        ):
            ownership.set_owner("sample", "*", root=self.root)
        code, out, _ = self._run("status")
        self.assertEqual(0, code)
        self.assertIn("local-only", out)
        backend.registry_file_exists.assert_not_called()
        backend.set_owner.assert_not_called()
        self.assertFalse((self.root / ".agents-live.toml").exists())

    def test_enable_requires_a_backend_without_rewriting_config(self) -> None:
        config = self.root / ".agents-live.toml"
        original = 'agent_directories = ["Extra"]\n'
        config.write_text(original, encoding="utf-8")
        with mock.patch.object(ownership, "_backend", return_value=None):
            code, _, err = self._run("enable")
        self.assertEqual(1, code)
        self.assertIn("OWNERSHIP_REGISTRY", err)
        self.assertEqual(original, config.read_text(encoding="utf-8"))

    def test_malformed_registry_refuses_before_rewriting_config(self) -> None:
        config = self.root / ".agents-live.toml"
        original = 'agent_directories = ["Extra"]\n'
        config.write_text(original, encoding="utf-8")
        backend = mock.Mock()
        backend.registry_file_exists.return_value = True
        backend.load_owners.side_effect = ownership.OwnershipUnavailableError(
            "owners document malformed")
        with mock.patch.object(ownership, "_backend", return_value=backend):
            code, _, err = self._run("enable")
        self.assertEqual(1, code)
        self.assertIn("malformed", err)
        self.assertEqual(original, config.read_text(encoding="utf-8"))

    def test_status_reports_declared_but_unavailable(self) -> None:
        (self.root / ".agents-live.toml").write_text(
            'ownership = "registry"\n', encoding="utf-8")
        with mock.patch.object(ownership, "_backend", return_value=None):
            code, out, _ = self._run("status")
        self.assertEqual(1, code)
        self.assertIn("registry declared but unavailable", out)

    def test_enable_validates_then_writes_the_declaration(self) -> None:
        backend = mock.Mock()
        backend.registry_file_exists.return_value = False
        with mock.patch.object(ownership, "_backend", return_value=backend):
            code, out, _ = self._run("enable")
        self.assertEqual(0, code)
        self.assertIn("Registry ownership enabled", out)
        self.assertEqual("registry", ownership.mode(self.root))
        backend.registry_file_exists.assert_called_once_with(root=self.root)
        backend.load_owners.assert_not_called()

    def test_existing_registry_is_validated_and_remains_enabled(self) -> None:
        config = self.root / ".agents-live.toml"
        original = 'ownership = "registry"\n'
        config.write_text(original, encoding="utf-8")
        backend = mock.Mock()
        backend.registry_file_exists.return_value = True
        backend.load_owners.return_value = {"sample": "*"}
        with mock.patch.object(ownership, "_backend", return_value=backend):
            code, out, _ = self._run("enable")
        self.assertEqual(0, code)
        self.assertIn("already enabled", out)
        self.assertEqual(original, config.read_text(encoding="utf-8"))
        backend.load_owners.assert_called_once_with(
            rate_limit_secs=0, root=self.root)


class TestRunsAreRecordedUnderOneName(TempRepository):
    """However an agent is named on the command line, it has one history.

    `run --name <display name>` recorded under that name while the
    scheduled form recorded under the identifier, so an agent accumulated
    two log files. Identifier-keyed readers saw only one of them, which
    hid manual runs from the dashboard's history, cost, and health
    columns, and made the older file decide a row's colour.
    """

    def _spec(self):
        self.skill("named", [
            'agents-live.selector: "fake/echo"',
            'agents-live.schedule: "0 8 * * *"',
        ])
        return agent.load("named", root=self.root)

    def _dispatch(self, requested: str):
        runner = mock.Mock()
        runner.run_child.return_value = ChildResult(
            ("fake",), 0, '{"text":"done"}', "")
        return dispatch(
            Firing(requested, str(self.root), "manual"), runner=runner)

    def test_a_run_named_by_display_name_lands_in_the_identifier_log(self) -> None:
        spec = self._spec()
        outcome = self._dispatch("named")
        self.assertTrue(outcome.ok, outcome)
        logs = paths.repo_state_dir(self.root) / "logs"
        self.assertEqual(
            [f"{spec.identifier}.jsonl"],
            sorted(path.name for path in logs.glob("named*.jsonl")))
        records = obs.load(obs.files(logs))
        self.assertEqual(
            {spec.identifier},
            {r["agent_name"] for r in records if r.get("phase") == "done"})

    def test_both_invocation_forms_share_one_history(self) -> None:
        spec = self._spec()
        self._dispatch("named")
        self._dispatch(spec.identifier)
        logs = paths.repo_state_dir(self.root) / "logs"
        self.assertEqual(
            [f"{spec.identifier}.jsonl"],
            sorted(path.name for path in logs.glob("named*.jsonl")))
        done = [r for r in obs.load(obs.files(logs))
                if r.get("phase") == "done"]
        self.assertEqual(2, len(done))


    def test_the_post_processor_is_handed_the_value_not_the_prose(self) -> None:
        """A provider wraps its answer in prose and a session footer, and
        the processor is the reason the value was extracted at all.
        Handing it the surrounding text made it fail on 24,715 bytes that
        do not begin with JSON."""
        self.skill("contracted", [
            'agents-live.selector: "fake/echo"',
            'agents-live.schedule: "0 8 * * *"',
            'agents-live.post-processor: "record.sh"',
        ])
        directory = self.root / "Agents" / "contracted"
        script = directory / "record.sh"
        script.write_text("#!/bin/sh\ncat >/dev/null\n", encoding="utf-8")
        script.chmod(0o755)

        answer = {"files": [{"path": "out.md", "content": "line one\nline two"}]}
        wrapped = (
            "Here is the result:\n\n" + json.dumps(answer)
            + "\n\nAI Credits 1.2 (3s)\nResume copilot --resume=abc\n")
        runner = mock.Mock()
        runner.run_child.side_effect = [
            ChildResult(("fake",), 0, json.dumps({"text": wrapped}), ""),
            ChildResult(("sh",), 0, "", ""),
        ]
        outcome = dispatch(
            Firing("contracted", str(self.root), "manual"), runner=runner)
        self.assertTrue(outcome.ok, outcome)
        handed = runner.run_child.call_args_list[-1].kwargs["input_text"]
        self.assertEqual(answer, json.loads(handed))


class TestPromptFitsTheHostCommandLine(unittest.TestCase):
    """A prompt that outgrows the command line must say so plainly.

    POSIX allows a command line into the megabytes, so a definition
    that grew past 32767 characters ran there for months and failed on
    Windows as `WinError 206`, "the filename or extension is too long"
    - naming the one thing that was not wrong.
    """

    def test_a_posix_host_imposes_no_limit(self) -> None:
        with mock.patch.object(hostruntime, "_IS_WINDOWS", False):
            self.assertIsNone(
                hostruntime.command_line_overflow(["copilot", "-p", "x" * 90000]))

    def test_a_windows_host_reports_how_far_over_the_prompt_is(self) -> None:
        with mock.patch.object(hostruntime, "_IS_WINDOWS", True):
            self.assertIsNone(
                hostruntime.command_line_overflow(["copilot", "-p", "hello"]))
            overflow = hostruntime.command_line_overflow(
                ["copilot", "-p", "x" * 40000])
            self.assertIsNotNone(overflow)
            self.assertGreater(overflow, 0)

    def test_the_failure_names_the_prompt_rather_than_a_filename(self) -> None:
        """The remedy is the definition's, so the message must point there.

        This drives the real spawn seam every provider uses, including
        plugin providers, because the legacy agent path is not the one
        that reported the original failure.
        """
        from agents_live.runtime.hosts.processes import LocalChildRunner

        with mock.patch.object(hostruntime, "_IS_WINDOWS", True):
            result = LocalChildRunner().run_child(["copilot", "-p", "x" * 70000])
        self.assertNotEqual(0, result.returncode)
        self.assertIn("prompt too large", result.stderr)
        self.assertIn("70000", result.stderr)

    def test_a_prompt_that_fits_still_reaches_the_child(self) -> None:
        """The guard must not stand between ordinary runs and their work."""
        from agents_live.runtime.hosts.processes import LocalChildRunner

        result = LocalChildRunner().run_child([sys.executable, "-c", "print(42)"])
        self.assertEqual(0, result.returncode)
        self.assertEqual("42", result.stdout.strip())


class TestActivationHandoff(TempRepository):
    def setUp(self) -> None:
        super().setUp()
        self.install = self.root / "installation"
        patch = mock.patch.dict(os.environ, {
            deploy.layout.ENV_INSTALL_ROOT: str(self.install)})
        patch.start()
        self.addCleanup(patch.stop)
        _root, self.host = self.enterContext(isolated_host(self.root))
        patch = mock.patch.object(install_generation, "WATCHER_GRACE_SECONDS", 0)
        patch.start()
        self.addCleanup(patch.stop)
        self.projects = [self.root, self.root / "second"]
        self.intent = {}
        for index, project in enumerate(self.projects):
            project.mkdir(exist_ok=True)
            (project / ".agents-live.toml").write_text(
                'ownership = "registry"\n' if index else "", encoding="utf-8")
            self.skill(f"watcher-{index}", [
                'agents-live.selector: "copilot"',
                'agents-live.watch: "src/** debounce 1s"',
                'agents-live.schedule: "0 9 * * *"',
            ], root=project)
            identifier = agent.load(f"watcher-{index}", root=project).identifier
            self.intent[project] = frozenset({identifier})
            state.replace(project, {identifier})
        patch = mock.patch.object(ownership, "load_owners", return_value={
            identifier: ownership.current_owner_id()})
        patch.start()
        self.addCleanup(patch.stop)
        patch = mock.patch.object(repos, "load", return_value={
            "repos": {str(index): str(project)
                      for index, project in enumerate(self.projects)},
            "default_repo": None,
        })
        patch.start()
        self.addCleanup(patch.stop)
        self.old, self.new = [deploy.generation.build(
            version, populate=lambda target: target.mkdir(parents=True),
            validate=lambda target: None,
        ) for version in ("6.9.0", "6.9.1")]
        deploy.generation.activate(self.old)
        self.assertFalse(lifecycle.converge().failed)
        self.before = self.host.trigger_store.list()

    def assert_restored(self, version: str) -> None:
        self.assertEqual(version, deploy.pointer.read().generation)
        self.assertEqual(
            {item.key: item for item in self.before},
            {item.key: item for item in self.host.trigger_store.list()})
        self.assertEqual(2, len(self.host.supervisor.owned("watcher")))
        for project, expected in self.intent.items():
            self.assertEqual(expected, state.load(project).agents)

    def maintain(self, command, **kwargs):
        self.assertEqual(["internal", "maintain", "--skip-updates"], command[1:])
        selected = deploy.generation.load(deploy.pointer.read().generation)
        self.assertEqual(str(install_generation.executable(selected)), command[0])
        self.assertFalse(lifecycle.converge().failed)
        return ""

    def test_public_activation_quiesces_then_restores_all_started_agents(self) -> None:
        from agents_live.cli.commands import generations

        replace = deploy.generation._replace_current

        def select(target, **kwargs):
            self.assertEqual([], self.host.trigger_store.list())
            self.assertEqual([], self.host.supervisor.owned("watcher"))
            replace(target, **kwargs)

        with (
            mock.patch.object(generations, "_require_self_managed"),
            mock.patch.object(install_generation, "_run", side_effect=self.maintain),
            mock.patch.object(deploy.generation, "_replace_current", side_effect=select),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(0, generations.main(["activate", self.new.name]))
        self.assert_restored(self.new.name)

    def test_live_old_generation_run_survives_activation_without_overlap(self) -> None:
        from agents_live.dispatch import _RunLock

        identifier = next(iter(self.intent[self.root]))
        lock = _RunLock(self.root, identifier)
        self.assertTrue(lock.acquire())
        document = lock.path.read_bytes()
        command = subprocess.list2cmdline([
            str(install_generation.executable(self.old)),
            "--repo", str(self.root), "run", identifier, "-p", "maintain",
        ])
        try:
            with (
                mock.patch.object(hostruntime, "process_command_lines", return_value=[
                    (os.getpid(), "synthetic activation process"), (4242, command),
                ]),
                mock.patch.object(install_generation, "_run", side_effect=self.maintain),
            ):
                install_generation.activate_generation(self.new)
                self.assert_restored(self.new.name)
                outcome = dispatch(Firing(identifier, str(self.root), "manual"))
            self.assertEqual("already-running", outcome.message)
            self.assertEqual(document, lock.path.read_bytes())
            self.assertEqual(self.old, deploy.generation.load(self.old.name))
        finally:
            lock.release()

    def test_unreadable_run_lock_does_not_block_activation_or_allow_overlap(self) -> None:
        identifier = next(iter(self.intent[self.root]))
        lock = paths.repo_state_dir(self.root) / "locks" / f"{identifier}.lock"
        lock.parent.mkdir(parents=True)
        lock.write_text("{", encoding="ascii")
        with mock.patch.object(install_generation, "_run", side_effect=self.maintain):
            install_generation.activate_generation(self.new)
        self.assert_restored(self.new.name)
        self.assertEqual("{", lock.read_text(encoding="ascii"))
        outcome = dispatch(Firing(identifier, str(self.root), "manual"))
        self.assertEqual("already-running", outcome.message)

    def test_old_generation_maintenance_refuses_before_withdrawing_triggers(self) -> None:
        for prefix in (
            [str(install_generation.executable(self.old))],
            [str(install_generation._interpreter(self.old.path)),
             "-I", "-P", "-m", "agents_live.cli"],
        ):
            command = subprocess.list2cmdline([
                *prefix, "--repo", str(self.root), "internal", "maintain",
            ])
            with self.subTest(prefix=prefix), mock.patch.object(
                    hostruntime, "process_command_lines", return_value=[
                        (os.getpid(), "synthetic activation process"), (4242, command),
                    ]):
                with self.assertRaisesRegex(deploy.generation.GenerationError, "runtime process 4242"):
                    install_generation.activate_generation(self.new)
            self.assert_restored(self.old.name)

    def test_dispatch_releases_launch_gate_before_work_and_records_completion_after_activation(self) -> None:
        from agents_live.runtime import handoff

        identifier = next(iter(self.intent[self.root]))
        bundle = self.projects[0] / "Agents" / "watcher-0" / "SKILL.md"
        bundle.write_text(bundle.read_text(encoding="utf-8").replace(
            'agents-live.selector: "copilot"', 'agents-live.selector: "fake/echo"'),
            encoding="utf-8")
        runner = mock.Mock()

        def running(*args, **kwargs):
            with handoff.gate(operation="probe"):
                pass
            install_generation.activate_generation(self.new)
            self.assert_restored(self.new.name)
            duplicate = dispatch(Firing(identifier, str(self.root), "manual"))
            self.assertEqual("already-running", duplicate.message)
            return ChildResult(("fake",), 0, '{"text":"done"}', "")

        runner.run_child.side_effect = running
        with mock.patch.object(install_generation, "_run", side_effect=self.maintain):
            outcome = dispatch(Firing(identifier, str(self.root), "manual"), runner=runner)
        self.assertTrue(outcome.ok, outcome)
        records = obs.load(obs.files(paths.repo_state_dir(self.root) / "logs"))
        self.assertTrue(any(
            record.get("run_id") == outcome.run_id
            and record.get("phase") == "done" and record.get("status") == "ok"
            for record in records))
        runner.run_child.side_effect = None
        runner.run_child.return_value = ChildResult(("fake",), 0, '{"text":"next"}', "")
        self.assertTrue(dispatch(
            Firing(identifier, str(self.root), "manual"), runner=runner).ok)

    def test_convergence_failure_restores_previous_selection_and_intent(self) -> None:
        from agents_live.dispatch import _RunLock

        def maintain(command, **kwargs):
            if command[0] == str(install_generation.executable(self.new)):
                raise deploy.generation.GenerationError("new maintenance failed")
            return self.maintain(command, **kwargs)

        lock = _RunLock(self.root, next(iter(self.intent[self.root])))
        self.assertTrue(lock.acquire())
        document = lock.path.read_bytes()
        try:
            with mock.patch.object(install_generation, "_run", side_effect=maintain):
                with self.assertRaisesRegex(deploy.generation.GenerationError, "new maintenance failed"):
                    install_generation.activate_generation(self.new)
            self.assert_restored(self.old.name)
            self.assertEqual(document, lock.path.read_bytes())
        finally:
            lock.release()

    def test_trigger_removal_failure_restores_previous_runtime(self) -> None:
        from agents_live.runtime import handoff

        remove = self.host.trigger_store.remove
        epoch = handoff.commit_epoch()
        count = 0

        def failing_remove(key):
            nonlocal count
            count += 1
            if count == 2:
                raise OSError("trigger store unavailable")
            remove(key)

        with (
            mock.patch.object(self.host.trigger_store, "remove", side_effect=failing_remove),
            mock.patch.object(install_generation, "_run", side_effect=self.maintain),
        ):
            with self.assertRaisesRegex(deploy.generation.GenerationError, "trigger store unavailable"):
                install_generation.activate_generation(self.new)
        self.assert_restored(self.old.name)
        self.assertGreaterEqual(handoff.commit_epoch(), epoch + 6)
        self.assertEqual(0, handoff.commit_epoch() % 2)

    def test_activation_between_plan_and_commit_invalidates_old_runtime_artifacts(self) -> None:
        from agents_live.runtime import handoff

        original_render = self.host.render
        original_plan = lifecycle.plan_maintenance
        plans = []

        def selected_render(subscription):
            rendered = original_render(subscription)
            selected = deploy.pointer.read().generation
            return replace(rendered, fingerprint=f"{rendered.fingerprint}:{selected}")

        def plan_then_activate():
            prepared = original_plan()
            plans.append(prepared)
            if len(plans) == 1:
                before = handoff.commit_epoch()
                install_generation.activate_generation(self.new)
                self.assertGreater(handoff.commit_epoch(), before)
                self.assertEqual(prepared.inputs, lifecycle._maintenance_inputs())
            return prepared

        with (
            mock.patch.object(self.host, "render", side_effect=selected_render),
            mock.patch.object(lifecycle, "plan_maintenance", side_effect=plan_then_activate),
            mock.patch.object(install_generation, "_run", side_effect=self.maintain),
        ):
            self.assertEqual(0, internal.main(["maintain"]))
        self.assertEqual(2, len(plans))
        self.assertEqual(self.new.name, deploy.pointer.read().generation)
        self.assertTrue(all(
            trigger.fingerprint.endswith(f":{self.new.name}")
            for trigger in self.host.trigger_store.list()))

    def test_unavailable_process_inventory_refuses_without_mutation(self) -> None:
        with mock.patch.object(hostruntime, "process_command_lines", return_value=[]):
            with self.assertRaisesRegex(deploy.generation.GenerationError, "process inventory"):
                install_generation.activate_generation(self.new)
        self.assert_restored(self.old.name)

    def test_lingering_watcher_prevents_pointer_switch(self) -> None:
        with (
            mock.patch.object(self.host.supervisor, "terminate"),
            mock.patch.object(install_generation, "_run", side_effect=self.maintain),
        ):
            with self.assertRaisesRegex(deploy.generation.GenerationError, "did not stop"):
                install_generation.activate_generation(self.new)
        self.assert_restored(self.old.name)

    def test_activation_preserves_busy_watcher_tree_and_stops_idle_watchers(self) -> None:
        from agents_live.runtime import handoff

        for descendant in (False, True):
            with self.subTest(descendant=descendant):
                deploy.generation.activate(self.old)
                busy, idle = self.host.supervisor.owned("watcher")
                owner = busy.pid + 10000 if descendant else busy.pid
                lock = paths.repo_state_dir(self.root) / "locks" / "active.lock"
                lock.parent.mkdir(parents=True, exist_ok=True)
                lock.write_text(json.dumps({"pid": owner}), encoding="ascii")
                stop = self.host.supervisor.terminate

                def stopping(process):
                    if process == idle:
                        lock.unlink()
                    stop(process)

                def inventory():
                    return [
                        (os.getpid(), "synthetic activation process"),
                        *((process.pid, subprocess.list2cmdline([
                            str(install_generation.executable(self.old)),
                            "--repo", str(self.root), "internal", "watch-loop", "sample",
                        ])) for process in self.host.supervisor.owned("watcher")),
                    ]

                with (
                    mock.patch.object(handoff, "pid_exists", return_value=True),
                    mock.patch.object(hostruntime, "process_command_lines",
                                      side_effect=inventory),
                    mock.patch.object(hostruntime, "process_parent_ids",
                                      return_value={owner: busy.pid}),
                    mock.patch.object(self.host.supervisor, "terminate",
                                      side_effect=stopping) as terminate,
                    mock.patch.object(install_generation, "_run", side_effect=self.maintain),
                ):
                    install_generation.activate_generation(self.new)
                self.assert_restored(self.new.name)
                self.assertNotIn(mock.call(busy), terminate.call_args_list)
                self.assertIn(mock.call(idle), terminate.call_args_list)
                self.assertIn(busy, self.host.supervisor.owned("watcher"))
                lock.unlink(missing_ok=True)

    def test_busy_watcher_is_preserved_when_activation_rolls_back(self) -> None:
        from agents_live.runtime import handoff

        busy = self.host.supervisor.owned("watcher")[0]
        lock = paths.repo_state_dir(self.root) / "locks" / "active.lock"
        lock.parent.mkdir(parents=True, exist_ok=True)
        lock.write_text(json.dumps({"pid": busy.pid}), encoding="ascii")

        def maintain(command, **kwargs):
            self.maintain(command, **kwargs)
            if command[0] == str(install_generation.executable(self.new)):
                raise deploy.generation.GenerationError("partial maintenance")

        with (
            mock.patch.object(handoff, "pid_exists", return_value=True),
            mock.patch.object(self.host.supervisor, "terminate",
                              wraps=self.host.supervisor.terminate) as terminate,
            mock.patch.object(install_generation, "_run", side_effect=maintain),
        ):
            with self.assertRaisesRegex(deploy.generation.GenerationError, "partial maintenance"):
                install_generation.activate_generation(self.new)
        self.assertNotIn(mock.call(busy), terminate.call_args_list)
        self.assertIn(busy, self.host.supervisor.owned("watcher"))
        self.assertTrue(lock.exists())
        self.assert_restored(self.old.name)

    def test_convergence_defers_busy_watcher_replacement_until_run_finishes(self) -> None:
        from agents_live.runtime import handoff

        busy = self.host.supervisor.owned("watcher")[0]
        stale = replace(busy, fingerprint="old-generation")
        self.host.supervisor.processes[busy.key] = stale
        lock = paths.repo_state_dir(self.root) / "locks" / "active.lock"
        lock.parent.mkdir(parents=True, exist_ok=True)
        lock.write_text(json.dumps({"pid": stale.pid}), encoding="ascii")
        with (
            mock.patch.object(handoff, "pid_exists", return_value=True),
            mock.patch.object(self.host.supervisor, "terminate",
                              wraps=self.host.supervisor.terminate) as terminate,
            mock.patch.object(self.host.supervisor, "spawn_detached",
                              wraps=self.host.supervisor.spawn_detached) as spawn,
        ):
            self.assertFalse(lifecycle.converge().failed)
            terminate.assert_not_called()
            spawn.assert_not_called()
            self.assertIn(stale, self.host.supervisor.owned("watcher"))
            lock.unlink()
            self.assertFalse(lifecycle.converge().failed)
            terminate.assert_called_once_with(stale)
            spawn.assert_called_once()
        self.assertNotIn(stale, self.host.supervisor.owned("watcher"))
        self.assert_restored(self.old.name)

    def test_busy_watcher_finishes_records_then_hands_off_after_pause_is_cleared(self) -> None:
        identifier = next(iter(self.intent[self.root]))
        bundle = self.root / "Agents" / "watcher-0" / "SKILL.md"
        bundle.write_text(bundle.read_text(encoding="utf-8").replace(
            'agents-live.selector: "copilot"', 'agents-live.selector: "fake/echo"'),
            encoding="utf-8")
        watcher = self.host.supervisor.owned("watcher")[0]
        busy = replace(watcher, pid=os.getpid())
        self.host.supervisor.processes[busy.key] = busy
        source = mock.Mock()
        changed = self.root / "src" / "changed.txt"
        changed.parent.mkdir()
        polls = []

        def poll(_timeout):
            polls.append(True)
            if len(polls) == 1:
                return [str(changed)]
            if len(polls) == 2:
                time.sleep(1.05)
                return []
            self.fail("the old watcher polled again instead of retiring")

        source.poll.side_effect = poll

        def running(*args, **kwargs):
            install_generation.activate_generation(self.new)
            self.assertIn(busy, self.host.supervisor.owned("watcher"))
            duplicate = dispatch(Firing(identifier, str(self.root), "watch"))
            self.assertEqual("already-running", duplicate.message)
            return ChildResult(("fake",), 0, '{"text":"done"}', "")

        self.host.child_runner.run_child = mock.Mock(side_effect=running)
        metadata = artifacts.InvocationMetadata(
            busy.key, f"repo:{self.root}", f"agent:{identifier}")
        with (
            mock.patch.object(self.host, "change_source", return_value=source),
            mock.patch.object(internal, "_runtime_is_current",
                              side_effect=lambda: deploy.pointer.read().generation == self.old.name),
            mock.patch.object(internal.shutil, "which",
                              return_value=str(install_generation.executable(self.new))),
            mock.patch.object(self.host.supervisor, "terminate",
                              wraps=self.host.supervisor.terminate) as terminate,
            mock.patch.object(self.host.supervisor, "spawn_detached",
                              wraps=self.host.supervisor.spawn_detached) as spawn,
            mock.patch.object(install_generation, "_run", side_effect=self.maintain),
        ):
            self.assertEqual(0, internal._watch(
                argparse.Namespace(name=identifier, watch_expression=None), metadata))
        self.assertNotIn(mock.call(busy), terminate.call_args_list)
        source.stop.assert_called_once()
        self.assertEqual(2, len(polls))
        replacement = spawn.call_args_list[-1].args[0]
        self.assertEqual(str(install_generation.executable(self.new)), replacement[0])
        self.assertNotIn(busy, self.host.supervisor.owned("watcher"))
        records = obs.load(obs.files(paths.repo_state_dir(self.root) / "logs"))
        self.assertTrue(any(
            record.get("phase") == "done" and record.get("status") == "ok"
            for record in records))
        self.assert_restored(self.new.name)

    def test_watcher_handoff_obeys_launch_gate_before_spawning(self) -> None:
        from agents_live.runtime import handoff
        from agents_live.runtime.watchloop import run as run_watchloop

        watcher = self.host.supervisor.owned("watcher")[0]
        self.host.supervisor.processes.pop(watcher.key)
        metadata = artifacts.InvocationMetadata(
            watcher.key, f"repo:{self.root}", "agent:watcher-0")
        source = mock.Mock()

        def retire():
            internal._restart_watcher(
                argparse.Namespace(name="watcher-0"), self.root, "src/**", metadata)

        with (
            mock.patch.object(internal, "_WATCHER_HANDOFF_GATE_WAIT_SECONDS", 0,
                              create=True),
            mock.patch.object(self.host.supervisor, "spawn_detached",
                              wraps=self.host.supervisor.spawn_detached) as spawn,
        ):
            with handoff.gate(operation="maintenance"):
                with self.assertRaises(hostruntime.LockBusy):
                    run_watchloop(
                        source, runtime.parse_watch("src/**"), root=self.root,
                        fire=lambda _: self.fail("retired watcher fired"),
                        should_continue=lambda: False, on_retire=retire)
            spawn.assert_not_called()

            original_spawn = self.host.supervisor.spawn_detached

            def gated_spawn(*args, **kwargs):
                with self.assertRaises(hostruntime.LockBusy), handoff.gate():
                    pass
                return original_spawn(*args, **kwargs)

            with mock.patch.object(self.host.supervisor, "spawn_detached",
                                   side_effect=gated_spawn):
                run_watchloop(
                    source, runtime.parse_watch("src/**"), root=self.root,
                    fire=lambda _: self.fail("retired watcher fired"),
                    should_continue=lambda: False, on_retire=retire)
            self.assertEqual(1, spawn.call_count)
        self.assertEqual(2, source.stop.call_count)

    def test_watcher_handoff_keeps_an_existing_subscription_owner(self) -> None:
        from agents_live.runtime.watchloop import run as run_watchloop

        watcher = self.host.supervisor.owned("watcher")[0]
        metadata = artifacts.InvocationMetadata(
            watcher.key, f"repo:{self.root}", "agent:watcher-0")
        source = mock.Mock()
        with (
            mock.patch.object(hostruntime, "process_parent_ids", return_value={}),
            mock.patch.object(self.host.supervisor, "spawn_detached",
                              wraps=self.host.supervisor.spawn_detached) as spawn,
        ):
            run_watchloop(
                source, runtime.parse_watch("src/**"), root=self.root,
                fire=lambda _: self.fail("retired watcher fired"),
                should_continue=lambda: False,
                on_retire=lambda: internal._restart_watcher(
                    argparse.Namespace(name="watcher-0"), self.root, "src/**", metadata))
        spawn.assert_not_called()
        source.stop.assert_called_once()
        self.assertIn(watcher, self.host.supervisor.owned("watcher"))

    def test_maintenance_rechecks_a_handoff_owner_after_planning(self) -> None:
        from agents_live.runtime import handoff

        watcher = self.host.supervisor.owned("watcher")[0]
        self.host.supervisor.processes.pop(watcher.key)
        prepared = lifecycle.plan_maintenance()
        self.assertIn(watcher.key, [
            op.key for op in prepared.runtime_plan.operations
            if op.kind == "start-watcher"])
        replacement = replace(watcher, pid=watcher.pid + 10000)
        self.host.supervisor.processes[watcher.key] = replacement
        owned = self.host.supervisor.owned
        checks = []

        def gated_inventory(*args, **kwargs):
            with self.assertRaises(hostruntime.LockBusy), handoff.gate():
                pass
            checks.append(True)
            return owned(*args, **kwargs)

        with (
            mock.patch.object(self.host.supervisor, "owned",
                              side_effect=gated_inventory),
            mock.patch.object(self.host.supervisor, "spawn_detached",
                              wraps=self.host.supervisor.spawn_detached) as spawn,
            handoff.gate(operation="maintenance"),
        ):
            result = lifecycle.commit_maintenance(prepared)
        self.assertFalse(result.failed)
        self.assertIn("start not needed: watcher is already alive", [
            op.detail for op in result.done
            if op.kind == "start-watcher" and op.key == watcher.key])
        self.assertTrue(checks)
        spawn.assert_not_called()
        self.assertIn(replacement, self.host.supervisor.owned("watcher"))

    def test_watcher_handoff_ignores_its_retiring_launcher_ancestor(self) -> None:
        from agents_live.runtime.watchloop import run as run_watchloop

        watcher = self.host.supervisor.owned("watcher")[0]
        parent = replace(watcher, pid=88888)
        self.host.supervisor.processes[watcher.key] = parent
        metadata = artifacts.InvocationMetadata(
            watcher.key, f"repo:{self.root}", "agent:watcher-0")
        deploy.generation.activate(self.new)
        with (
            mock.patch.object(hostruntime, "process_parent_ids",
                              return_value={os.getpid(): parent.pid}),
            mock.patch.object(internal.shutil, "which",
                              return_value=str(deploy.layout.command_path())),
            mock.patch.object(self.host.supervisor, "spawn_detached",
                              wraps=self.host.supervisor.spawn_detached) as spawn,
        ):
            run_watchloop(
                mock.Mock(), runtime.parse_watch("src/**"), root=self.root,
                fire=lambda _: self.fail("retired watcher fired"),
                should_continue=lambda: False,
                on_retire=lambda: internal._restart_watcher(
                    argparse.Namespace(name="watcher-0"), self.root, "src/**", metadata))
        spawn.assert_called_once()
        self.assertEqual(str(install_generation.executable(self.new)),
                         spawn.call_args.args[0][0])

    def test_duplicate_windows_watcher_inventory_is_independent_of_posix_layout(self) -> None:
        with (
            mock.patch.object(deploy.layout, "command_path",
                              return_value=deploy.layout.current_path() / "bin" / "agents-live"),
            mock.patch.object(install_generation, "_interpreter",
                              side_effect=lambda root: root / "bin" / "python"),
        ):
            self.test_maintenance_removes_duplicate_watcher_trees_preferring_selected_generation()

    def test_maintenance_removes_duplicate_watcher_trees_preferring_selected_generation(self) -> None:
        from agents_live.runtime import convergence, handoff

        subscription = next(
            item for item in lifecycle.plan_maintenance().collected.subscriptions
            if item.kind == "watch")
        deploy.generation.activate(self.new)
        self.host.supervisor = WindowsProcesses()
        with mock.patch.object(windowshost, "cli_executable_path",
                               return_value=deploy.layout.current_path()
                               / "Scripts" / "agents-live.exe"):
            rendered = windowshost.WindowsHost().render(subscription)
        self.host.render = lambda _: rendered
        rows = {}

        def add(pid, generation, python=False):
            command = list(rendered.watcher_argv)
            if python:
                command.insert(0, str(generation.path / "Scripts" / "python.exe"))
            rows[pid] = subprocess.list2cmdline(command)

        # Stable-launcher fingerprints match; only interpreter generation differs.
        add(19700, self.new)
        add(19701, self.new, python=True)
        add(19720, self.new)
        add(19721, self.new, python=True)
        add(19610, self.old)
        add(19611, self.old, python=True)
        lock = paths.repo_state_dir(self.root) / "locks" / "active.lock"
        lock.parent.mkdir(parents=True, exist_ok=True)
        lock.write_text(json.dumps({"pid": 19611}), encoding="ascii")

        def stop(pid):
            rows.pop(pid)
            rows.pop(pid + 1, None)  # Terminating the root also stops its child.

        with (
            mock.patch.object(hostruntime, "process_command_lines",
                              side_effect=lambda: list(rows.items())),
            mock.patch.object(hostruntime, "process_start_time",
                              side_effect=lambda pid: 1 if pid < 19700 else 2),
            mock.patch.object(hostruntime, "process_parent_ids",
                              return_value={19701: 19700, 19611: 19610, 19721: 19720}),
            mock.patch.object(handoff, "pid_exists", return_value=True),
            mock.patch.object(hostruntime, "terminate", side_effect=stop) as terminate,
            mock.patch.object(self.host.supervisor, "watcher_health", return_value="watching"),
        ):
            with handoff.gate():
                self.assertFalse(convergence.converge(
                    (subscription,), _host=self.host).failed)
            terminate.assert_called_once_with(19720)
            lock.unlink()
            with handoff.gate():
                self.assertFalse(convergence.converge(
                    (subscription,), _host=self.host).failed)
            self.assertEqual([mock.call(19720), mock.call(19610)],
                             terminate.call_args_list)
            self.assertEqual({19700, 19701}, set(rows))
            with handoff.gate():
                self.assertFalse(convergence.converge(
                    (subscription,), _host=self.host).done)

    def test_changed_watcher_replaces_entire_launcher_tree_without_stopping_busy_run(self) -> None:
        from agents_live.runtime import convergence, handoff, watcher

        subscription = next(
            item for item in lifecycle.plan_maintenance().collected.subscriptions
            if item.kind == "watch")
        self.host.supervisor = WindowsProcesses()
        with mock.patch.object(windowshost, "cli_executable_path",
                               return_value=install_generation.executable(self.old)):
            old = windowshost.WindowsHost().render(subscription)
        with mock.patch.object(windowshost, "cli_executable_path",
                               return_value=install_generation.executable(self.new)):
            desired = windowshost.WindowsHost().render(
                replace(subscription, trigger="docs/**"))
        self.host.render = lambda _: desired
        rows = {
            19700: subprocess.list2cmdline(old.watcher_argv),
            19701: subprocess.list2cmdline((
                str(install_generation._interpreter(self.old.path)),
                *old.watcher_argv)),
        }
        lock = paths.repo_state_dir(self.root) / "locks" / "active.lock"
        lock.parent.mkdir(parents=True, exist_ok=True)
        lock.write_text(json.dumps({"pid": 19701}), encoding="ascii")

        def stop(pid):
            rows.pop(pid)
            if pid == 19700:
                rows.pop(19701, None)
            # Stopping the child does not immediately retire its launcher.

        def spawn(argv, **kwargs):
            rows[19800] = subprocess.list2cmdline(argv)
            return mock.Mock(pid=19800, created_at=1)

        with (
            mock.patch.object(hostruntime, "process_command_lines",
                              side_effect=lambda: list(rows.items())),
            mock.patch.object(hostruntime, "process_start_time", return_value=1),
            mock.patch.object(hostruntime, "process_parent_ids",
                              return_value={19701: 19700}),
            mock.patch.object(handoff, "pid_exists", return_value=True),
            mock.patch.object(hostruntime, "terminate", side_effect=stop) as terminate,
            mock.patch.object(watcher, "spawn", side_effect=spawn) as start,
            mock.patch.object(self.host.supervisor, "watcher_health", return_value="watching"),
        ):
            with handoff.gate():
                busy = convergence.converge((subscription,), _host=self.host)
            self.assertFalse(busy.failed)
            self.assertIn("start deferred: watcher has an active run",
                          [operation.detail for operation in busy.done])
            terminate.assert_not_called()
            start.assert_not_called()
            self.assertEqual({19700, 19701}, set(rows))
            lock.unlink()
            with handoff.gate():
                result = convergence.converge((subscription,), _host=self.host)
            self.assertFalse(result.failed)
            terminate.assert_called_once_with(19700)
            start.assert_called_once()
            self.assertEqual({19800}, set(rows))
            self.assertEqual(["stop-watcher", "start-watcher"],
                             [operation.kind for operation in result.done])

    def test_lingering_stale_watcher_reports_replacement_failure(self) -> None:
        watcher = self.host.supervisor.owned("watcher")[0]
        stale = replace(watcher, fingerprint="stale")
        self.host.supervisor.processes[watcher.key] = stale
        with (
            mock.patch.object(self.host.supervisor, "terminate") as terminate,
            mock.patch.object(self.host.supervisor, "spawn_detached") as spawn,
        ):
            result = lifecycle.converge()
        terminate.assert_called_once_with(stale)
        spawn.assert_not_called()
        self.assertIn(
            ("start-watcher", "replacement deferred: stale watcher is still alive"),
            [(operation.kind, error) for operation, error in result.failed])
        self.assertFalse(result.health.healthy)
        self.assertIn(stale, self.host.supervisor.owned("watcher"))

    def test_old_run_lock_acquired_during_withdrawal_does_not_prevent_switch(self) -> None:
        from agents_live.dispatch import _RunLock

        lock = _RunLock(self.root, next(iter(self.intent[self.root])))
        remove = self.host.trigger_store.remove

        def remove_and_launch(key):
            remove(key)
            lock.acquire()

        try:
            with (
                mock.patch.object(self.host.trigger_store, "remove", side_effect=remove_and_launch),
                mock.patch.object(install_generation, "_run", side_effect=self.maintain),
            ):
                install_generation.activate_generation(self.new)
            self.assert_restored(self.new.name)
            self.assertTrue(lock.path.exists())
        finally:
            lock.release()

    def test_failed_target_maintenance_stops_new_watchers_before_rollback(self) -> None:
        def maintain(command, **kwargs):
            self.maintain(command, **kwargs)
            if command[0] == str(install_generation.executable(self.new)):
                raise deploy.generation.GenerationError("partial maintenance")

        replace = deploy.generation._replace_current

        def select(target, **kwargs):
            self.assertEqual([], self.host.supervisor.owned("watcher"))
            replace(target, **kwargs)

        with (
            mock.patch.object(install_generation, "_run", side_effect=maintain),
            mock.patch.object(deploy.generation, "_replace_current", side_effect=select),
        ):
            with self.assertRaisesRegex(deploy.generation.GenerationError, "partial maintenance"):
                install_generation.activate_generation(self.new)
        self.assert_restored(self.old.name)

    def test_launch_gate_blocks_dispatch_and_convergence(self) -> None:
        from agents_live.runtime import handoff

        identifier = next(iter(self.intent[self.root]))
        with handoff.gate():
            outcome = dispatch(Firing(identifier, str(self.root), "manual"))
            self.assertEqual("skipped", outcome.status)
            self.assertEqual("runtime-activation", outcome.message)
            with self.assertRaises(lifecycle.CollectionUnavailable):
                lifecycle.converge()
        self.assert_restored(self.old.name)

    def test_mutation_holding_launch_gate_refuses_activation_without_mutation(self) -> None:
        from agents_live.runtime import handoff

        with handoff.gate(operation="convergence"):
            with self.assertRaisesRegex(deploy.generation.GenerationError, "launch gate wait expired"):
                install_generation.activate_generation(self.new)
        self.assert_restored(self.old.name)


class TestMaintenancePlanning(TempRepository):
    def setUp(self) -> None:
        super().setUp()
        _root, self.host = self.enterContext(isolated_host(self.root))
        repos.ensure_registered(self.root)
        self.identifiers = []
        for name in ("first", "second"):
            self.skill(name, [
                'agents-live.selector: "copilot"',
                'agents-live.schedule: "0 9 * * *"',
            ])
            self.identifiers.append(agent.load(name, root=self.root).identifier)
        state.replace(self.root, {self.identifiers[0]})

    def test_slow_planning_and_health_do_not_exclude_launches(self) -> None:
        from agents_live.runtime import convergence, handoff

        phases = []

        def free(phase, call):
            def checked(*args, **kwargs):
                with handoff.gate(operation="probe"):
                    phases.append(phase)
                return call(*args, **kwargs)
            return checked

        def gated(call):
            def checked(*args, **kwargs):
                with self.assertRaises(hostruntime.LockBusy), handoff.gate():
                    pass
                return call(*args, **kwargs)
            return checked

        write = paths.atomic_write_text

        def written(path, *args, **kwargs):
            if path == paths.health_beacon_path():
                with handoff.gate(operation="probe"):
                    phases.append("beacon")
            return write(path, *args, **kwargs)

        with (
            mock.patch.object(self.host.trigger_store, "list",
                              side_effect=free("inventory", self.host.trigger_store.list)) as inventory,
            mock.patch.object(self.host.supervisor, "owned",
                              side_effect=free("watchers", self.host.supervisor.owned)) as watchers,
            mock.patch.object(lifecycle, "collect", side_effect=free("collection", lifecycle.collect)),
            mock.patch.object(self.host, "legacy_agents", side_effect=free("legacy", self.host.legacy_agents)),
            mock.patch.object(self.host, "render", side_effect=free("render", self.host.render)),
            mock.patch.object(convergence, "diff", side_effect=free("diff", convergence.diff)),
            mock.patch.object(self.host, "health", side_effect=free("health", self.host.health)),
            mock.patch.object(internal.retention, "maintain",
                              side_effect=free("retention", internal.retention.maintain)),
            mock.patch.object(self.host, "prepare", side_effect=gated(self.host.prepare)),
            mock.patch.object(self.host.trigger_store, "install",
                              side_effect=gated(self.host.trigger_store.install)),
            mock.patch.object(state, "replace", side_effect=gated(state.replace)),
            mock.patch.object(paths, "atomic_write_text", side_effect=written),
        ):
            self.assertEqual(0, internal.main(["maintain"]))
            self.assertEqual(1, inventory.call_count)
            self.assertEqual(1, watchers.call_count)
        self.assertEqual(
            {"inventory", "watchers", "collection", "legacy", "render", "diff",
             "health", "retention", "beacon"}, set(phases))
        self.assertEqual(2, len(self.host.trigger_store.list()))

    def test_concurrent_start_invalidates_removal_and_preserves_new_trigger(self) -> None:
        from agents_live.runtime import handoff

        first, second = self.identifiers
        self.assertFalse(lifecycle.converge().failed)
        discovered = lifecycle._discover(self.root)[1]
        trigger = self.host.render(discovered[second][0])
        self.host.trigger_store.install(trigger)
        original_plan = lifecycle.plan_maintenance
        plans = []

        def plan_then_start():
            prepared = original_plan()
            plans.append(prepared)
            if len(plans) == 1:
                self.assertIn(trigger.key, [
                    op.key for op in prepared.runtime_plan.operations
                    if op.kind == "remove-trigger"])
                self.assertFalse(lifecycle.converge(
                    additions={self.root: {second}}).failed)
            return prepared

        before = handoff.commit_epoch()
        with (
            mock.patch.object(lifecycle, "plan_maintenance", side_effect=plan_then_start),
            mock.patch.object(self.host.trigger_store, "remove",
                              wraps=self.host.trigger_store.remove) as removed,
        ):
            self.assertEqual(0, internal.main(["maintain"]))
        self.assertEqual(2, len(plans))
        removed.assert_not_called()
        self.assertIn(trigger.key, {item.key for item in self.host.trigger_store.list()})
        self.assertEqual({first, second}, set(state.load(self.root).agents))
        self.assertGreater(handoff.commit_epoch(), before)

    def test_concurrent_stop_is_not_undone_by_a_stale_install(self) -> None:
        identifier = self.identifiers[0]
        original_plan = lifecycle.plan_maintenance
        calls = []

        def plan_then_stop():
            prepared = original_plan()
            calls.append(prepared)
            if len(calls) == 1:
                self.assertFalse(lifecycle.converge(
                    removals={self.root: {identifier}}).failed)
            return prepared

        with mock.patch.object(lifecycle, "plan_maintenance", side_effect=plan_then_stop):
            self.assertEqual(0, internal.main(["maintain"]))
        self.assertEqual(2, len(calls))
        self.assertFalse(state.load(self.root).agents)
        self.assertEqual(
            {"runtime"}, {item.target for item in self.host.trigger_store.list()})

    def test_started_and_registry_tokens_detect_changes_without_epoch_writes(self) -> None:
        for changed in ("started", "registry"):
            with self.subTest(changed=changed):
                state.replace(self.root, {self.identifiers[0]})
                original_plan = lifecycle.plan_maintenance
                calls = []

                def plan_then_edit():
                    prepared = original_plan()
                    calls.append(prepared)
                    if len(calls) == 1:
                        if changed == "started":
                            state.replace(self.root, set(self.identifiers))
                        else:
                            second_root = self.root / "registered"
                            second_root.mkdir()
                            repos.ensure_registered(second_root)
                    return prepared

                with mock.patch.object(lifecycle, "plan_maintenance", side_effect=plan_then_edit):
                    self.assertEqual(0, internal.main(["maintain"]))
                self.assertEqual(2, len(calls))
                if changed == "started":
                    self.assertEqual(set(self.identifiers), set(state.load(self.root).agents))

    def test_continuous_commits_defer_cleanly_after_three_plans(self) -> None:
        self.assertFalse(lifecycle.converge().failed)
        paths.atomic_write_text(
            paths.health_beacon_path(), '{"status":"healthy","ts":"retained"}\n')
        beacon = paths.health_beacon_path().read_bytes()
        baseline = self.host.trigger_store.list()
        original_plan = lifecycle.plan_maintenance

        def invalidate():
            prepared = original_plan()
            self.assertFalse(lifecycle.converge().failed)
            return prepared

        with (
            mock.patch.object(lifecycle, "plan_maintenance", side_effect=invalidate) as planning,
            mock.patch.object(lifecycle, "commit_maintenance",
                              wraps=lifecycle.commit_maintenance) as committing,
            mock.patch.object(internal, "_retry_sleep") as sleeping,
        ):
            self.assertEqual(0, internal.main(["maintain"]))
        self.assertEqual(3, planning.call_count)
        committing.assert_not_called()
        sleeping.assert_not_called()
        self.assertEqual(baseline, self.host.trigger_store.list())
        self.assertEqual(beacon, paths.health_beacon_path().read_bytes())
        records = obs.load([internal.adminlog.log_path()])
        self.assertEqual(1, sum(
            record.get("operation") == "maintenance_deferred" for record in records))
        terminal = records[-1]
        self.assertEqual("deferred", terminal["status"])
        self.assertEqual(3, terminal["plan_attempts"])
        self.assertEqual(0, terminal["exit_code"])
        self.assertFalse(any(record.get("error_category") == "maintenance_failed" for record in records))

    def test_failed_and_partial_commits_advance_epoch(self) -> None:
        from agents_live.runtime import handoff

        before = handoff.commit_epoch()
        original_install = self.host.trigger_store.install

        def partially_install(rendered):
            original_install(rendered)
            if rendered.target != "runtime":
                raise OSError("failed after writing trigger")

        with (
            mock.patch.object(self.host.trigger_store, "install", side_effect=partially_install),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            self.assertEqual(1, internal.main(["maintain"]))
        self.assertGreater(handoff.commit_epoch(), before)
        self.assertEqual(0, handoff.commit_epoch() % 2)
        self.assertEqual(2, len(self.host.trigger_store.list()))
        before = handoff.commit_epoch()
        with mock.patch.object(self.host.trigger_store, "install", side_effect=OSError("refused")):
            self.assertTrue(lifecycle.converge(
                additions={self.root: {self.identifiers[1]}}).failed)
        self.assertGreater(handoff.commit_epoch(), before)
        self.assertEqual(0, handoff.commit_epoch() % 2)

    def test_plan_observed_mid_commit_cannot_be_used_after_writer_finishes(self) -> None:
        from agents_live.runtime import handoff

        prepared = []
        original_install = self.host.trigger_store.install

        def snapshot_during_install(rendered):
            if not prepared:
                prepared.append(lifecycle.plan_maintenance())
            original_install(rendered)

        with mock.patch.object(self.host.trigger_store, "install", side_effect=snapshot_during_install):
            self.assertFalse(lifecycle.converge().failed)
        self.assertEqual(1, prepared[0].epoch % 2)
        with handoff.gate():
            self.assertFalse(lifecycle.maintenance_plan_current(prepared[0]))

    def test_epoch_write_failures_refuse_or_leave_an_invalid_partial_commit(self) -> None:
        from agents_live.runtime import handoff

        write = paths.atomic_write_text
        before = state.load(self.root)
        for fail_on in (1, 2):
            with self.subTest(fail_on=fail_on):
                writes = []

                def denied(path, content, **kwargs):
                    if path.name == "runtime-commit-epoch":
                        writes.append(content)
                        if len(writes) == fail_on:
                            raise OSError("epoch write denied")
                    return write(path, content, **kwargs)

                with (
                    mock.patch.object(paths, "atomic_write_text", side_effect=denied),
                    contextlib.redirect_stderr(io.StringIO()),
                ):
                    self.assertEqual(1, internal.main(["maintain"]))
                self.assertEqual(before, state.load(self.root))
                self.assertFalse(paths.health_beacon_path().exists())
                if fail_on == 1:
                    self.assertEqual([], self.host.trigger_store.list())
                    self.assertEqual(0, handoff.commit_epoch())
                else:
                    self.assertEqual(2, len(self.host.trigger_store.list()))
                    self.assertEqual(1, handoff.commit_epoch() % 2)
                    self.assertEqual(0, internal.main(["maintain"]))
                    self.assertEqual(0, handoff.commit_epoch() % 2)
                    self.assertTrue(paths.health_beacon_path().exists())

    def test_interrupted_epoch_requires_fresh_planning_before_recovery(self) -> None:
        from agents_live.runtime import handoff

        paths.atomic_write_text(paths.state_home() / "runtime-commit-epoch", "1\n")
        with mock.patch.object(lifecycle, "plan_maintenance",
                               wraps=lifecycle.plan_maintenance) as planning:
            self.assertEqual(0, internal.main(["maintain"]))
        self.assertEqual(2, planning.call_count)
        self.assertEqual(2, len(self.host.trigger_store.list()))
        self.assertEqual(0, handoff.commit_epoch() % 2)
        self.assertTrue(paths.health_beacon_path().exists())

    def test_dry_run_does_not_commit_adoption_or_take_the_gate(self) -> None:
        from agents_live.runtime import handoff

        discovered = lifecycle._discover(self.root)[1]
        self.host.trigger_store.install(self.host.render(discovered[self.identifiers[0]][0]))
        (paths.repo_state_dir(self.root) / "started.json").unlink()
        with mock.patch.object(handoff, "gate", side_effect=AssertionError("preview acquired gate")):
            self.assertEqual(0, internal.main(["maintain", "--dry-run"]))
        self.assertFalse(state.load(self.root).initialized)
        self.assertEqual(0, handoff.commit_epoch())
        self.assertFalse(paths.health_beacon_path().exists())


class TestClockActivationHandoff(TempRepository):
    def test_stale_holder_metadata_is_not_reported_as_current(self) -> None:
        from agents_live.runtime import handoff

        for key, value in (("acquisition", "stale"), ("pid", -1), ("acquired_at", time.time() + 3600)):
            with self.subTest(key=key), handoff.gate(operation="dispatch", run_id="current"):
                holder_path = paths.state_home() / "activation-holder.json"
                holder = json.loads(holder_path.read_text(encoding="utf-8"))
                holder[key] = value
                paths.atomic_write_text(holder_path, json.dumps(holder))
                with self.assertRaises(hostruntime.LockBusy) as raised:
                    with handoff.gate():
                        pass
                self.assertEqual("unknown", raised.exception.observation["holder_operation"])
                self.assertNotIn("holder_run_id", raised.exception.observation)

    def test_holder_metadata_io_cannot_orphan_dispatch_lock(self) -> None:
        from agents_live.runtime import handoff

        original_write = paths.atomic_write_text
        original_unlink = Path.unlink
        for failure in ("write", "unlink"):
            with self.subTest(failure=failure):
                def write(path, *args, **kwargs):
                    if failure == "write" and path.name == "activation-holder.json":
                        raise PermissionError("holder write denied")
                    return original_write(path, *args, **kwargs)

                def unlink(path, *args, **kwargs):
                    if failure == "unlink" and path.name == "activation-holder.json":
                        raise PermissionError("holder unlink denied")
                    return original_unlink(path, *args, **kwargs)

                with mock.patch.object(paths, "atomic_write_text", side_effect=write), mock.patch.object(Path, "unlink", new=unlink):
                    self.assertEqual("success", self.fire(now=self.instant).status)
                    self.assertEqual("success", self.fire(now=self.instant).status)
                with handoff.gate():
                    pass

    def test_maintenance_waits_for_dispatch_and_records_holder(self) -> None:
        from agents_live.cli.commands import internal
        from agents_live.runtime import handoff

        repos.ensure_registered(self.root)
        elapsed = [0.0]
        process_clock = time.monotonic
        original_sleep = handoff.sleep
        gate = handoff.gate(operation="dispatch", run_id="collision", agent=self.identifier, repository=str(self.root))
        from contextvars import Context
        holder_context = Context()
        holder_context.run(gate.__enter__)
        def advance(seconds):
            elapsed[0] += seconds
            if elapsed[0] >= 0.2:
                holder_context.run(gate.__exit__, None, None, None)
            original_sleep(0)
        try:
            with mock.patch.object(handoff, "monotonic", side_effect=lambda: elapsed[0]), mock.patch.object(handoff, "sleep", side_effect=advance):
                self.assertIs(process_clock, time.monotonic)
                self.assertEqual(0, internal.main(["maintain"]))
        finally:
            holder_context.run(gate.__exit__, None, None, None)
        records = obs.load([internal.adminlog.log_path()])
        terminal = next(record for record in reversed(records) if record.get("operation") == "maintenance" and record["status"] != "start")
        self.assertGreaterEqual(terminal["waited_s"], 0.2)
        self.assertEqual("dispatch", terminal["holder_operation"])
        self.assertEqual("collision", terminal["holder_run_id"])
        self.assertEqual(self.identifier, terminal["holder_agent"])
        self.assertEqual(str(self.root), terminal["holder_repository"])
        from agents_live.cli.main import main
        stdout = io.StringIO()
        stderr = io.StringIO()
        with mock.patch.dict(os.environ), contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = main(["--repo", str(self.root), "--json", "logs", "--all", "--sql",
                "select waited_s, holder_operation, holder_run_id, holder_agent, holder_repository from log where operation = 'maintenance' and status = 'ok'"])
        self.assertEqual(0, code, stdout.getvalue() + stderr.getvalue())
        queried = json.loads(stdout.getvalue())["records"][0]
        self.assertEqual("dispatch", queried["holder_operation"])
        self.assertEqual("collision", queried["holder_run_id"])
        self.assertGreaterEqual(float(queried["waited_s"]), 0.2)
        self.assertEqual(2, len(runtime.current().trigger_store.list()))
        self.assertEqual("success", self.fire(now=self.instant).status)

    def test_maintenance_expiry_defers_once_preserving_health(self) -> None:
        from agents_live.cli.commands import internal
        from agents_live.runtime import handoff

        paths.atomic_write_text(paths.health_beacon_path(), '{"status":"healthy","ts":"retained"}\n')
        before = paths.health_beacon_path().read_bytes()
        elapsed = [0.0]
        process_clock = time.monotonic
        def advance(seconds):
            elapsed[0] += seconds
        with handoff.gate(operation="activation"), mock.patch.object(handoff, "monotonic", side_effect=lambda: elapsed[0]), mock.patch.object(handoff, "sleep", side_effect=advance), mock.patch.object(internal, "_retry_sleep", side_effect=advance):
            self.assertIs(process_clock, time.monotonic)
            self.assertEqual(0, internal.main(["maintain"]))
        self.assertEqual(before, paths.health_beacon_path().read_bytes())
        records = obs.load([internal.adminlog.log_path()])
        deferred = [record for record in records if record.get("operation") == "maintenance_deferred"]
        self.assertEqual(1, len(deferred))
        self.assertEqual("activation", deferred[0]["holder_operation"])
        terminal = records[-1]
        self.assertEqual(1, terminal["retry_count"])
        self.assertEqual(30, terminal["retry_wait_s"])
        self.assertEqual("deferred", terminal["status"])
        self.assertEqual(0, terminal["exit_code"])
        self.assertFalse(any(record.get("error_category") == "maintenance_failed" for record in records))
        self.assertEqual([], runtime.current().trigger_store.list())

    def test_maintenance_releases_launch_gate_before_collection_and_retention(self) -> None:
        from agents_live.cli.commands import internal
        from agents_live.runtime import handoff

        repos.ensure_registered(self.root)
        collect = lifecycle.collect
        retain = internal.retention.maintain
        checks = []
        def collected(**kwargs):
            if kwargs.get("persist") is False:
                with handoff.gate(operation="probe"):
                    checks.append("collection")
            return collect(**kwargs)
        def retained(root):
            with handoff.gate(operation="probe"):
                checks.append("retention")
            return retain(root)
        with mock.patch.object(lifecycle, "collect", side_effect=collected), mock.patch.object(internal.retention, "maintain", side_effect=retained):
            self.assertEqual(0, internal.main(["maintain"]))
        self.assertIn("collection", checks)
        self.assertIn("retention", checks)
        self.assertEqual("success", self.fire(now=self.instant).status)

    def setUp(self) -> None:
        super().setUp()
        self.enterContext(isolated_host(self.root))
        bundle = self.skill("clock-work", [
            'agents-live.selector: "none"',
            'agents-live.schedule: "0 9 * * *"',
            'agents-live.post-processor: "record.py"',
        ])
        (bundle / "record.py").write_text(
            "print('done')\n", encoding="utf-8")
        self.identifier = agent.load("clock-work", root=self.root).identifier
        state.replace(self.root, {self.identifier})
        self.runner = mock.Mock()
        self.runner.run_child.return_value = ChildResult(("processor",), 0, "done", "")
        self.instant = datetime(2026, 9, 15, 9, 0, 59).astimezone()

    @contextlib.contextmanager
    def held_gate(self):
        from agents_live.runtime import handoff

        holder = subprocess.Popen(
            [sys.executable, "-c", (
                "from unittest.mock import patch\n"
                "from agents_live.cli import lifecycle\n"
                "from agents_live import runtime\n"
                "from agents_live.runtime.hosts.memory import MemoryHost\n"
                "runtime.configure(MemoryHost())\n"
                "collect = lifecycle.collect\n"
                "def paused_collect(**kwargs):\n"
                " print('locked', flush=True)\n"
                " input()\n"
                " return collect(**kwargs)\n"
                "with patch.object(lifecycle, 'collect', side_effect=paused_collect):\n"
                " lifecycle.converge()\n"
            )], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True,
        )
        try:
            self.assertEqual("locked", holder.stdout.readline().strip())
            with self.assertRaises(hostruntime.LockBusy), handoff.gate():
                pass
            yield holder
        finally:
            if holder.poll() is None:
                holder.kill()
            holder.communicate()

    def fire(self, *, now=None):
        return dispatch(
            Firing(self.identifier, str(self.root), "clock"),
            runner=self.runner, now=now,
        )

    def test_clock_waits_for_interprocess_activation_gate(self) -> None:
        with self.held_gate() as holder:
            release = threading.Timer(0.3, lambda: holder.communicate("release\n"))
            release.start()
            try:
                outcome = self.fire(now=self.instant)
            finally:
                release.join(10)
        self.assertEqual("success", outcome.status, outcome)
        self.assertEqual(1, self.runner.run_child.call_count)

    def test_original_due_minute_survives_wait(self) -> None:
        with self.held_gate() as holder:
            with mock.patch("agents_live.dispatch.datetime") as clock:
                clock.now.return_value = self.instant

                def release():
                    clock.now.return_value = self.instant + timedelta(seconds=2)
                    holder.communicate("release\n")

                timer = threading.Timer(0.3, release)
                timer.start()
                try:
                    outcome = self.fire()
                finally:
                    timer.join(10)
        self.assertEqual("success", outcome.status, outcome)
        self.assertEqual(1, self.runner.run_child.call_count)

    def test_stopped_during_wait_does_not_execute(self) -> None:
        with self.held_gate() as holder:
            def stop_and_release():
                state.replace(self.root, set())
                holder.communicate("release\n")

            timer = threading.Timer(0.3, stop_and_release)
            timer.start()
            try:
                outcome = self.fire(now=self.instant)
            finally:
                timer.join(10)
        self.assertEqual("not-started", outcome.message)
        self.runner.run_child.assert_not_called()

    def test_competing_clock_launch_keeps_single_flight(self) -> None:
        entered = threading.Event()
        finish = threading.Event()
        outcomes = []

        def process(*args, **kwargs):
            entered.set()
            if not finish.wait(10):
                raise RuntimeError("test processor release timed out")
            return ChildResult(("processor",), 0, "done", "")

        self.runner.run_child.side_effect = process
        with self.held_gate() as holder:
            first = threading.Thread(target=lambda: outcomes.append(self.fire(now=self.instant)))
            first.start()
            holder.communicate("release\n")
            try:
                self.assertTrue(entered.wait(10))
                second = self.fire(now=self.instant)
                self.assertEqual("already-running", second.message)
            finally:
                finish.set()
                first.join(10)
        self.assertEqual(1, len(outcomes))
        self.assertEqual("success", outcomes[0].status)
        self.assertEqual(1, self.runner.run_child.call_count)

    def test_deadline_exhaustion_is_a_failure_not_a_skip(self) -> None:
        with self.held_gate(), mock.patch(
                "agents_live.dispatch._CLOCK_ACTIVATION_WAIT_SECONDS", 0.1):
            outcome = self.fire(now=self.instant)
        self.assertFalse(outcome.ok)
        self.assertEqual("failed", outcome.status)
        self.assertEqual("runtime_activation_timeout", outcome.category)
        self.runner.run_child.assert_not_called()

    @unittest.skipUnless(os.name == "nt", "Windows Task Scheduler")
    @unittest.skipUnless(os.environ.get("AGENTS_LIVE_TEST_NATIVE") == "1", "explicit native opt-in")
    @allow_native_runtime()
    def test_native_clock_survives_maintenance_exactly_once(self) -> None:
        import socket
        import uuid
        from agents_live.runtime.hosts import task_scheduler

        now = datetime.now().astimezone()
        due = (now + timedelta(minutes=2)).replace(second=0, microsecond=0)
        schedule = f"{due.minute} {due.hour} * * *"
        definition = self.root / "Agents" / "clock-work" / "SKILL.md"
        definition.write_text(definition.read_text().replace("0 9 * * *", schedule), encoding="utf-8")
        marker = self.root / "executions.txt"
        (definition.parent / "record.py").write_text(
            "from pathlib import Path\n"
            f"with Path({str(marker)!r}).open('a', encoding='utf-8') as output:\n"
            " output.write('executed\\n')\n", encoding="utf-8")
        name = f"test_clock_maintenance_{uuid.uuid4().hex}"
        task_path = f"{task_scheduler.TASK_FOLDER}\\{name}"
        environment = {key: os.environ[key] for key in (
            *_ISOLATED_HOMES, deploy.layout.ENV_INSTALL_ROOT, "AGENTS_LIVE_REPO")}
        with socket.socket() as listener, self.held_gate() as holder:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            listener.settimeout((due - now).total_seconds() + 40)
            program = self.root / "native-clock.py"
            program.write_text(
                "import json, os, socket\n"
                f"os.environ.update({environment!r})\n"
                "from agents_live.dispatch import Firing, dispatch\n"
                "from agents_live.runtime import handoff\n"
                "from agents_live.runtime.hosts import system\n"
                "from agents_live.runtime.hosts.processes import LocalChildRunner\n"
                f"with socket.create_connection({listener.getsockname()!r}) as connection:\n"
                " try:\n"
                "  with handoff.gate():\n"
                "   connection.sendall(b'not-contended\\n')\n"
                " except system.LockBusy:\n"
                "  connection.sendall(b'contended\\n')\n"
                f" outcome = dispatch(Firing({self.identifier!r}, {str(self.root)!r}, 'clock'), runner=LocalChildRunner())\n"
                " connection.sendall((json.dumps({'status': outcome.status, 'message': outcome.message, 'run_id': outcome.run_id}) + '\\n').encode())\n",
                encoding="utf-8")
            document = task_scheduler.build_task_xml(
                command=sys.executable,
                arguments=subprocess.list2cmdline([str(program)]),
                working_dir=str(self.root), schedules=[schedule],
                description="Isolated clock/maintenance regression",
                uri=task_path, user_id=task_scheduler.current_user_id(), now=now)
            xml_file = self.root / "task.xml"
            xml_file.write_text(document, encoding="utf-16")
            try:
                code, _output, error = task_scheduler._run([
                    "/Create", "/TN", task_path, "/XML", str(xml_file), "/F"])
                self.assertEqual(0, code, error)
                connection, _address = listener.accept()
                with connection:
                    connection.settimeout(45)
                    with connection.makefile("r", encoding="utf-8") as messages:
                        self.assertEqual("contended", messages.readline().strip())
                        timer = threading.Timer(0.3, lambda: holder.communicate("release\n"))
                        timer.start()
                        try:
                            outcome = json.loads(messages.readline())
                        finally:
                            timer.join(10)
                self.assertEqual("success", outcome["status"], outcome)
                self.assertEqual(["executed"], marker.read_text().splitlines())
                print(f"Native clock survived maintenance: due={due.isoformat()} run_id={outcome['run_id']} executions=1")
            finally:
                code, _output, error = task_scheduler._run([
                    "/Delete", "/TN", task_path, "/F"])
                self.assertEqual(0, code, error)


class TestCandidateUpgradePreflight(unittest.TestCase):
    def setUp(self) -> None:
        self.root, _host = self.enterContext(isolated_host())
        self.enterContext(mock.patch.object(plugins, "_sources", {}))
        self.project = self.root / "project"
        self.project.mkdir()
        (self.project / ".agents-live.toml").write_text(
            "[plugins.example]\npath = 'plugin.py'\n", encoding="utf-8")
        (self.project / "plugin.py").write_text(
            "CANDIDATE_EXPORT = True\n", encoding="utf-8")
        self.wheel = self.root / "agents_live-9.7.6-py3-none-any.whl"
        with zipfile.ZipFile(self.wheel, "w") as archive:
            archive.writestr(
                "agents_live-9.7.6.dist-info/METADATA",
                "Name: agents-live\nVersion: 9.7.6\n")
        self.loader = (
            "from pathlib import Path\n"
            "import json, runpy, tomllib\n"
            "def compatibility_errors(roots, *, runtime_requirement):\n"
            "    errors = []\n"
            "    for root in roots:\n"
            "        config = tomllib.loads((root / '.agents-live.toml').read_text())\n"
            "        source = root / config['plugins']['example']['path']\n"
            "        exports = runpy.run_path(str(source))\n"
            "        (root / 'candidate-probe.json').write_text(json.dumps({\n"
            "            'requirement': runtime_requirement, 'root': str(root)}))\n"
            "        print('candidate plugin import diagnostic')\n"
            "        if not exports.get('CANDIDATE_EXPORT'):\n"
            "            errors.append(\"plugin 'example': candidate rejects declaration\")\n"
            "    return errors\n"
        )
        self.enterContext(mock.patch.object(
            upgrade, "_targets", return_value=([("project", self.project)], [])))
        self.enterContext(mock.patch.object(repos, "entries", return_value=[]))
        self.installation = deploy.ownership.Installation(
            deploy.ownership.SELF, self.root / "running-python",
            self.root / "installation", "9.7.5", "9.7.5",
            deploy.pointer.ACTIVE, False, "temporary installation")
        self.describe = self.enterContext(mock.patch.object(
            deploy.ownership, "describe",
            return_value=self.installation))
        self.install = self.enterContext(mock.patch.object(
            install_generation, "install", side_effect=self._stage))
        self.enterContext(mock.patch.object(install_generation, "validate"))
        self.activate = self.enterContext(mock.patch.object(
            install_generation, "activate_generation"))
        self.enterContext(mock.patch.object(
            upgrade, "_refresh_with_installed_cli", return_value=0))

    def _stage(self, version, *, source, provenance):
        def populate(target):
            venv.EnvBuilder(with_pip=False).create(target)
            library = (target / "Lib" / "site-packages" if os.name == "nt"
                       else target / "lib" /
                       f"python{sys.version_info.major}.{sys.version_info.minor}" /
                       "site-packages")
            package = library / "agents_live"
            package.mkdir(parents=True)
            (package / "__init__.py").write_text("", encoding="utf-8")
            (package / "plugins.py").write_text(self.loader, encoding="utf-8")

        return deploy.generation.build(
            version, populate=populate, validate=lambda _target: None,
            provenance=provenance)

    def _upgrade(self, *, source=True):
        stderr = io.StringIO()
        arguments = ["agents-live upgrade", "--runtime-only"]
        if source:
            arguments.extend(["--from", str(self.wheel)])
        with (
            mock.patch.object(sys, "argv", arguments),
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(stderr),
        ):
            result = upgrade.main()
        return result, stderr.getvalue()

    def test_candidate_accepts_declaration_rejected_by_running_loader(self):
        self.assertIn("exposes none of", plugins.compatibility_errors(
            [self.project], runtime_requirement=str(self.wheel))[0])
        result, error = self._upgrade()
        self.assertEqual(0, result, error)
        self.install.assert_called_once()
        self.activate.assert_called_once()
        observation = json.loads(
            (self.project / "candidate-probe.json").read_text())
        self.assertEqual(str(self.wheel), observation["requirement"])
        self.assertEqual(str(self.project), observation["root"])

    def test_candidate_rejection_reports_its_own_message_before_selection(self):
        (self.project / "plugin.py").write_text(
            "CANDIDATE_EXPORT = False\n", encoding="utf-8")
        result, error = self._upgrade()
        self.assertEqual(1, result)
        self.assertIn("plugin 'example': candidate rejects declaration", error)
        self.assertNotIn("exposes none of", error)
        self.activate.assert_not_called()

    def test_candidate_checks_registered_projects_beyond_selected_repo(self):
        other = self.root / "other"
        other.mkdir()
        (other / ".agents-live.toml").write_text(
            "[plugins.example]\npath = 'plugin.py'\n", encoding="utf-8")
        (other / "plugin.py").write_text(
            "CANDIDATE_EXPORT = False\n", encoding="utf-8")
        with mock.patch.object(repos, "entries", return_value=[
                ("selected", str(self.project), None),
                ("other", str(other), None)]):
            result, error = self._upgrade()
        self.assertEqual(1, result)
        self.assertIn("candidate rejects declaration", error)
        self.assertTrue((other / "candidate-probe.json").is_file())
        self.activate.assert_not_called()

    def test_candidate_probe_cannot_start_fails_explicitly_before_selection(self):
        with mock.patch.object(
                install_generation, "_interpreter",
                return_value=self.root / "missing-python"):
            result, error = self._upgrade()
        self.assertEqual(1, result)
        self.assertIn("candidate plugin compatibility probe could not run", error)
        self.activate.assert_not_called()

    def test_candidate_probe_failure_and_invalid_output_fail_closed(self):
        for loader, detail in (
            ("raise RuntimeError('candidate import failed')\n",
             "candidate import failed"),
            ("def compatibility_errors(*args, **kwargs): return {'ok': True}\n",
             "invalid response"),
        ):
            with self.subTest(detail=detail):
                self.loader = loader
                self.wheel = self.root / (
                    f"agents_live-9.7.{7 if detail == 'invalid response' else 6}"
                    "-py3-none-any.whl")
                version = "9.7.7" if detail == "invalid response" else "9.7.6"
                with zipfile.ZipFile(self.wheel, "w") as archive:
                    archive.writestr(
                        f"agents_live-{version}.dist-info/METADATA",
                        f"Name: agents-live\nVersion: {version}\n")
                result, error = self._upgrade()
                self.assertEqual(1, result)
                self.assertIn(detail, error)
                self.activate.assert_not_called()

    def test_candidate_probe_timeout_blocks_selection(self):
        self.loader = (
            "import time\n"
            "def compatibility_errors(*args, **kwargs):\n"
            "    time.sleep(60)\n"
            "    return []\n")
        with mock.patch.object(upgrade, "PLUGIN_PROBE_TIMEOUT", 0.2):
            result, error = self._upgrade()
        self.assertEqual(1, result)
        self.assertIn("candidate plugin compatibility probe timed out", error)
        self.activate.assert_not_called()

    def test_candidate_keeps_registry_and_retired_definition_checks(self):
        agents = self.project / "Agents"
        agents.mkdir()
        (agents / "legacy.md").write_text(
            "---\nname: legacy\ndescription: Legacy definition.\n"
            "runtime: claude\nschedule: '0 8 * * *'\n---\nbody\n",
            encoding="utf-8")
        missing = self.root / "unavailable"
        with mock.patch.object(
                upgrade, "_targets", return_value=(
                    [("project", self.project), ("missing", missing)],
                    ["invalid registry entry"])):
            result, error = self._upgrade()
        self.assertEqual(1, result)
        self.assertIn("retired 5.x fields", error)
        self.assertIn("registered repository is unavailable", error)
        self.assertIn("invalid registry entry", error)
        self.install.assert_not_called()
        self.activate.assert_not_called()

    def test_candidate_cannot_stage_from_an_unmanaged_installation(self):
        from dataclasses import replace

        self.describe.return_value = replace(
            self.installation, owner=deploy.ownership.UNMANAGED)
        result, error = self._upgrade()
        self.assertEqual(1, result)
        self.assertIn("unsupported_installation", error)
        self.install.assert_not_called()
        self.activate.assert_not_called()

    def test_same_runtime_keeps_running_loader_preflight(self):
        result, error = self._upgrade(source=False)
        self.assertEqual(1, result)
        self.assertIn("exposes none of", error)
        self.install.assert_not_called()
        self.activate.assert_not_called()


class TestInstallationGenerations(unittest.TestCase):
    """Where an installation may write, and what it may never guess.

    #334 replaces the in-place `uv tool upgrade` with side-by-side
    generations and a pointer, and #369 supplies the ownership rules
    that decide who may move that pointer. The primitives land before
    the behavior does, so these hold the decisions the later steps
    depend on: a generation name that cannot escape the installation
    root, a pointer that refuses rather than guesses, an owner read from
    what is executing, a plan that never disturbs the active generation
    before the pointer moves, and a collector that keeps the rollback.
    """

    def test_generation_listing_separates_channel_source_and_local_dates(self) -> None:
        from agents_live.cli.commands import generations

        self._activate_generation("6.9.0.dev0+g123abcd")
        with mock.patch.dict(os.environ, {"AGENTS_LIVE_JSON": "1"}):
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                self.assertEqual(0, generations.main(["list"]))
        row = json.loads(output.getvalue())["versions"][0]
        self.assertEqual("development", row["channel"])
        self.assertIn("source", row)
        self.assertTrue(row["validated"].endswith("Z"))
        with mock.patch.dict(os.environ, {"AGENTS_LIVE_JSON": "0"}):
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                self.assertEqual(0, generations.main(["list"]))
        rendered = output.getvalue()
        self.assertIn("Validated", rendered)
        self.assertIn("development", rendered)
        self.assertNotIn("T", rendered.splitlines()[-1].split("  ")[-1].split()[0])
        self.assertNotIn("+00:00", rendered)

    def test_generation_release_status_is_explicit_and_preserves_artifact(self) -> None:
        self._activate_generation("6.9.0")
        built = deploy.generation.load("6.9.0")
        self.assertIsNone(deploy.generation.release_status(built))
        for status in ("candidate", "rejected", "released"):
            deploy.generation.classify(built.name, status)
            self.assertEqual(status, deploy.generation.release_status(built))
            self.assertEqual(built, deploy.generation.load(built.name))
        development = self._activate_generation("6.9.0.dev0+g123abcd")
        with self.assertRaises(deploy.generation.GenerationError):
            deploy.generation.classify(development.name, "released")

    def test_generation_activation_records_previous_and_selected_versions(self) -> None:
        from agents_live.obs import admin
        self._activate_generation("6.8.0")
        with mock.patch.object(admin, "record") as record:
            self._activate_generation("6.9.0.dev0+g123abcd")
        record.assert_called_once_with(
            "generation.activate", installation_root=str(self.root),
            previous="6.8.0", generation="6.9.0.dev0+g123abcd")

    def test_generation_listing_names_candidate_and_rejected_status(self) -> None:
        from agents_live.cli.commands import generations
        from dataclasses import replace
        for version, channel in (("6.9.0", "release-candidate"), ("6.9.2rc3", "candidate")):
            self._activate_generation(version)
            built = deploy.generation.load(version)
            candidate = replace(built, provenance=deploy.generation.Provenance(
                "local-artifact", "candidate.whl", "a" * 64),
                validated="2026-09-06T12:30:00+02:00")
            with self.subTest(version=version), \
                    mock.patch.object(deploy.generation, "load", return_value=candidate), \
                    mock.patch.object(deploy.layout, "installed_generations", return_value=[version]):
                deploy.generation.classify(version, "rejected")
                with mock.patch.dict(os.environ, {"AGENTS_LIVE_JSON": "1"}):
                    output = io.StringIO()
                    with contextlib.redirect_stdout(output):
                        generations.main(["list"])
                    row = json.loads(output.getvalue())["versions"][0]
                self.assertEqual(channel, row["channel"])
                self.assertEqual("local-artifact", row["source"])
                self.assertEqual("rejected", row["status"])
                self.assertEqual("2026-09-06T10:30:00Z", row["validated"])
                with mock.patch.dict(os.environ, {"AGENTS_LIVE_JSON": "0"}):
                    output = io.StringIO()
                    with contextlib.redirect_stdout(output):
                        generations.main(["list"])
                self.assertIn("local release candidate (rejected)", output.getvalue())

    def test_public_versions_command_replaces_generations(self) -> None:
        self._activate_generation("6.9.0.dev0+g123abcd")
        result = subprocess.run(
            [sys.executable, "-m", "agents_live.cli", "--json", "versions", "list"],
            capture_output=True, text=True, check=False)
        self.assertEqual(0, result.returncode, result.stderr)
        rows = json.loads(result.stdout)["versions"]
        self.assertEqual("6.9.0.dev0+g123abcd", rows[0]["version"])
        self.assertEqual("development", rows[0]["channel"])
        retired = subprocess.run(
            [sys.executable, "-m", "agents_live.cli", "--json", "generations", "list"],
            capture_output=True, text=True, check=False)
        self.assertNotEqual(0, retired.returncode)
        self.assertIn("unknown_command", retired.stdout + retired.stderr)

    def test_public_versions_classify_consumes_both_positionals(self) -> None:
        from agents_live.cli import main as cli_main
        from agents_live.cli.commands import generations

        self._activate_generation("6.9.0")
        with (
            mock.patch.object(generations, "_require_self_managed"),
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            for status in ("candidate", "rejected", "released"):
                with self.subTest(status=status):
                    self.assertEqual(0, cli_main(["versions", "classify", "6.9.0", status]))
                    self.assertEqual(status, deploy.generation.release_status(
                        deploy.generation.load("6.9.0")))
            for arguments in (["6.9.0"], ["6.9.0", "invalid"]):
                self.assertEqual(2, cli_main(["versions", "classify", *arguments]))
            self.assertEqual("released", deploy.generation.release_status(
                deploy.generation.load("6.9.0")))

    def test_generation_population_installs_only_agents_live(self) -> None:
        with (
            mock.patch.object(install_generation, "_run") as run,
            mock.patch.object(
                install_generation, "_interpreter", return_value=Path("python")),
        ):
            install_generation._populate(
                "uv", Path("candidate.whl"), "9.7.6", Path("generation"))

        install = run.call_args_list[1].args[0]
        self.assertEqual(str(Path("candidate.whl").resolve()), install[-1])
        self.assertNotIn("--with", install)

    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name).resolve() / "install"
        patched = mock.patch.dict(
            os.environ,
            {deploy.layout.ENV_INSTALL_ROOT: str(self.root),
             "XDG_STATE_HOME": str(Path(self.temporary.name) / "state")},
        )
        patched.start()
        self.addCleanup(patched.stop)
        path_patch = mock.patch.object(
            install_release, "_expose_command_root")
        path_patch.start()
        self.addCleanup(path_patch.stop)

    def _generation(self, name: str) -> Path:
        directory = deploy.layout.generation_dir(name)
        (directory / "bin").mkdir(parents=True, exist_ok=True)
        return directory

    def _activate_generation(self, name: str) -> deploy.generation.Generation:
        try:
            built = deploy.generation.load(name)
        except deploy.generation.GenerationError:
            built = deploy.generation.build(
                name,
                populate=lambda staging: (staging / "bin").mkdir(parents=True),
                validate=lambda _staging: None,
            )
        deploy.generation.activate(built)
        return built

    def _package_wheel(self, version: str) -> Path:
        wheel = (
            Path(self.temporary.name)
            / f"agents_live-{version}-py3-none-any.whl"
        )
        dist_info = f"agents_live-{version}.dist-info"
        files = {
            "agents_live/__init__.py": f'__version__ = "{version}"\n',
            "agents_live/cli/__init__.py": (
                "from agents_live import __version__\n"
                "def main():\n"
                "    import sys\n"
                "    if '--version' in sys.argv:\n"
                "        print(f'agents-live {__version__}')\n"
                "    else:\n"
                "        print('usage: agents-live [options]')\n"
            ),
            "agents_live/cli/__main__.py": (
                "from . import main\n"
                "main()\n"
            ),
            f"{dist_info}/METADATA": (
                "Metadata-Version: 2.1\n"
                "Name: agents-live\n"
                f"Version: {version}\n"
                "Requires-Python: >=3.12\n"
            ),
            f"{dist_info}/WHEEL": (
                "Wheel-Version: 1.0\n"
                "Generator: agents-live-tests\n"
                "Root-Is-Purelib: true\n"
                "Tag: py3-none-any\n"
            ),
            f"{dist_info}/entry_points.txt": (
                "[console_scripts]\n"
                "agents-live = agents_live.cli:main\n"
                "al = agents_live.cli:main\n"
            ),
        }
        record = "\n".join(f"{name},," for name in files)
        record += f"\n{dist_info}/RECORD,,\n"
        with zipfile.ZipFile(wheel, "w") as archive:
            for name, content in files.items():
                archive.writestr(name, content)
            archive.writestr(f"{dist_info}/RECORD", record)
        return wheel

    def test_windows_generation_path_precedes_retired_tool_bins(self) -> None:
        """The stable command must win lookup after uv migration."""
        command_root = Path("C:/Users/example/AppData/Local/agents-live/current/Scripts")
        key = mock.MagicMock()
        key.__enter__.return_value = key
        registry = mock.Mock()
        registry.HKEY_CURRENT_USER = object()
        registry.REG_EXPAND_SZ = 2
        registry.CreateKey.return_value = key
        registry.QueryValueEx.return_value = (
            "C:\\Users\\example\\.local\\bin;"
            f"{command_root};C:\\Windows",
            registry.REG_EXPAND_SZ,
        )
        with (
            mock.patch.object(hostruntime, "_IS_WINDOWS", True),
            mock.patch.dict(sys.modules, {"winreg": registry}),
        ):
            hostruntime.expose_user_path_directory(command_root)
        written = registry.SetValueEx.call_args.args[4].split(";")
        self.assertEqual(str(command_root), written[0])
        self.assertEqual(1, written.count(str(command_root)))

    def test_a_throwaway_install_root_never_touches_the_user_path(self) -> None:
        """A gate that installs into a temp root must leave no residue.

        POSIX contains a profile write by redirecting HOME. The Windows
        environment lives in the registry, which no environment variable
        redirects, so a readiness run left a permanent PATH entry pointing
        at a deleted temporary directory until the contract it already
        declared was actually honored.
        """
        command_root = Path("C:/Temp/throwaway/install/current/Scripts")
        registry = mock.Mock()
        registry.HKEY_CURRENT_USER = object()
        registry.REG_EXPAND_SZ = 2

        with (
            mock.patch.object(hostruntime, "_IS_WINDOWS", True),
            mock.patch.dict(sys.modules, {"winreg": registry}),
            mock.patch.dict(
                os.environ, {hostruntime.ENV_NO_PATH_UPDATE: "1"}),
        ):
            hostruntime.expose_user_path_directory(command_root)
            hostruntime.remove_user_path_directory(command_root)

        registry.CreateKey.assert_not_called()
        registry.OpenKey.assert_not_called()
        registry.SetValueEx.assert_not_called()

    def test_posix_uninstall_removes_only_its_own_path_entry(self) -> None:
        """An identical user-authored PATH export is not installer-owned."""
        home = Path(self.temporary.name) / "home"
        home.mkdir()
        profile = home / ".profile"
        command_root = home / ".local" / "bin"
        export = f'export PATH="{command_root}:$PATH"'
        with (
            mock.patch.object(hostruntime, "_IS_WINDOWS", False),
            mock.patch.object(hostruntime.Path, "home", return_value=home),
        ):
            profile.write_text(export + "\n", encoding="utf-8")
            hostruntime.expose_user_path_directory(command_root)
            hostruntime.remove_user_path_directory(command_root)
            self.assertEqual(export + "\n", profile.read_text(encoding="utf-8"))

            profile.write_text("", encoding="utf-8")
            hostruntime.expose_user_path_directory(command_root)
            self.assertIn(
                hostruntime._PROFILE_MARKER,
                profile.read_text(encoding="utf-8"),
            )
            hostruntime.remove_user_path_directory(command_root)
            remaining = profile.read_text(encoding="utf-8")
            self.assertNotIn(export, remaining)
            self.assertNotIn(hostruntime._PROFILE_MARKER, remaining)

            legacy_root = deploy.layout.command_root(self.root)
            legacy_export = f'export PATH="{legacy_root}:$PATH"'
            profile.write_text(
                f"{hostruntime._PROFILE_MARKER}\n{legacy_export}\n",
                encoding="utf-8",
            )
            uninstall._remove_command_exposure(self.root)
            self.assertNotIn(
                legacy_export, profile.read_text(encoding="utf-8"))

    def test_a_generation_name_cannot_escape_the_installation_root(self) -> None:
        """A staged generation writes wherever its name resolves.

        The name arrives from a version string, a release tag, or an
        operator's argument, and it is joined to a path. A name that
        climbs out of `versions/` is only observable afterwards, as a
        write somewhere the installer never meant to touch.
        """
        for name in ("", "   ", "..", "../evil", "a/b", "a\\b", "~",
                     "C:\\windows", ".hidden", "6.5.0/../..", "v 1"):
            with self.subTest(name=name):
                with self.assertRaises(deploy.layout.LayoutError):
                    deploy.layout.generation_dir(name)
        for name in ("6.5.0", "6.6.0rc1", "6.5.0+local.1", "2026.08.23-dev"):
            with self.subTest(name=name):
                directory = deploy.layout.generation_dir(name)
                self.assertEqual(
                    deploy.layout.generations_root(), directory.parent)
                self.assertIn(self.root, directory.parents)

    def test_activation_switches_only_the_stable_current_directory(
            self) -> None:
        """PATH stays fixed while current selects one immutable generation.

        Windows locks a running image, so activation must never rewrite that
        image. Rollback is the same directory-link switch in reverse.
        """
        old = self._activate_generation("6.5.0")
        new = self._activate_generation("6.6.0")
        self.assertEqual("6.6.0", deploy.pointer.read().generation)
        self.assertEqual(new.path.resolve(), deploy.layout.current_path().resolve())
        self.assertFalse((self.root / "current.json").exists())

        deploy.generation.activate(old)
        self.assertEqual("6.5.0", deploy.pointer.read().generation)
        self.assertEqual(old.path.resolve(), deploy.layout.current_path().resolve())

    def test_development_commits_are_distinct_immutable_generations(self) -> None:
        """Local-version commit suffixes prevent development install collisions."""
        first = self._activate_generation("6.6.1.dev0+gabc1234")
        second = self._activate_generation("6.6.1.dev0+gdef5678")

        self.assertNotEqual(first.path, second.path)
        self.assertTrue(first.path.is_dir())
        self.assertTrue(second.path.is_dir())
        self.assertEqual(
            "6.6.1.dev0+gdef5678", deploy.pointer.read().generation)
        self.assertEqual(
            second.path.resolve(), deploy.layout.current_path().resolve())

    def test_an_invalid_current_target_is_refused_not_guessed(
            self) -> None:
        """Guessing is how a host runs a generation nobody activated.

        With generations on disk, an implementation that recovered by picking
        the newest directory would look healthy and run something unactivated.
        """
        self._generation("6.5.0")
        self._generation("6.6.0")
        current = deploy.layout.current_path()
        current.mkdir(parents=True)
        with self.assertRaises(deploy.pointer.PointerError) as invalid:
            deploy.pointer.read()
        self.assertEqual(deploy.pointer.INVALID, invalid.exception.reason)

        found, state, detail = deploy.pointer.status()
        self.assertIsNone(found)
        self.assertEqual(deploy.pointer.INVALID, state)
        self.assertNotIn("6.6.0", detail)

    def test_only_a_generation_image_owns_the_runtime(
            self) -> None:
        """Package-manager and checkout processes cannot mutate an install."""
        generation = self._generation("6.5.0")
        deploy.generation._replace_current(generation, root=self.root)

        managed = deploy.ownership.describe(
            executable=generation / "bin" / "agents-live")
        self.assertEqual(deploy.ownership.SELF, managed.owner)
        self.assertEqual("6.5.0", managed.generation)
        self.assertFalse(managed.stale)
        self.assertIsNone(deploy.ownership.refusal(managed))

        elsewhere = deploy.ownership.describe(
            executable=Path(self.temporary.name) / "checkout" / "bin" / "python")
        self.assertEqual(deploy.ownership.UNMANAGED, elsewhere.owner)
        self.assertIsNotNone(deploy.ownership.refusal(elsewhere))

    def test_a_second_owner_is_reported_before_two_channels_can_race(
            self) -> None:
        """Two artifacts can answer to `agents-live` on one PATH.

        If both believe they may replace the runtime, an operator's
        `uv tool upgrade` rewrites a shim whose generation Agents Live
        owns, and the partial-replacement failure returns through a
        different door (#369).
        """
        self._generation("6.5.0")
        deploy.generation._replace_current(
            deploy.layout.generation_dir("6.5.0"), root=self.root)

        contested = deploy.ownership.describe(
            executable=Path(self.temporary.name) / "package-manager" / "python")
        self.assertTrue(contested.contested)
        self.assertIn("only one", contested.detail)
        self.assertIsNotNone(deploy.ownership.refusal(contested))
        plan = deploy.plan.plan_activation(
            target="6.6.0", current="6.5.0", installation=contested)
        self.assertFalse(plan.ok)
        self.assertEqual((), plan.steps)

    def test_nothing_disturbs_the_active_generation_before_the_pointer_moves(
            self) -> None:
        """Staging beside the active generation is the whole point.

        An in-place rewrite is what leaves an installation on neither
        version, so every step that runs before activation must be able
        to fail without an operator noticing, and activation itself must
        be the single reversible act.
        """
        plan = deploy.plan.plan_activation(target="6.6.0", current="6.5.0")
        self.assertTrue(plan.ok)
        activate = plan.index(deploy.plan.ACTIVATE)
        self.assertEqual(
            [], [step.name for step in plan.steps[:activate]
                 if step.touches_active])
        self.assertTrue(plan.steps[activate].reversible)
        self.assertEqual("6.5.0", plan.rollback_to)
        self.assertLess(activate, plan.index(deploy.plan.VERIFY))
        self.assertLess(plan.index(deploy.plan.STAGE), activate)

    def test_failed_validation_leaves_the_active_generation_untouched(
            self) -> None:
        """A broken candidate stays inert and rebuildable beside the active.

        The record, not the directory name, is what makes a generation
        usable. An interrupted build therefore has to leave something that
        no listing reports and the next attempt discards, or immutability
        would refuse to rewrite it and wedge the version permanently.
        """
        self._activate_generation("6.5.0")

        def populate(target: Path) -> None:
            target.mkdir(parents=True)
            (target / "runtime").write_text("candidate", encoding="utf-8")

        def reject(_target: Path) -> None:
            raise RuntimeError("smoke check failed")

        with self.assertRaises(deploy.generation.GenerationError) as failed:
            deploy.generation.build(
                "6.6.0", populate=populate, validate=reject)
        self.assertIn("smoke check failed", str(failed.exception))
        unsealed = deploy.layout.generation_dir("6.6.0")
        self.assertTrue(unsealed.is_dir())
        self.assertFalse(deploy.layout.is_sealed(unsealed))
        self.assertNotIn("6.6.0", deploy.layout.installed_generations())
        with self.assertRaises(deploy.generation.GenerationError):
            deploy.generation.load("6.6.0")
        self.assertEqual("6.5.0", deploy.pointer.read().generation)

        def validate(target: Path) -> None:
            self.assertFalse((target / "obsolete").exists())
            self.assertEqual(
                "candidate",
                (target / "runtime").read_text(encoding="utf-8"),
            )

        (unsealed / "obsolete").write_text(
            "from failed attempt", encoding="utf-8")
        built = deploy.generation.build(
            "6.6.0", populate=populate, validate=validate)
        self.assertEqual(
            deploy.layout.generation_dir("6.6.0"), built.path)
        self.assertTrue(deploy.layout.is_sealed(built.path))
        self.assertIn("6.6.0", deploy.layout.installed_generations())
        self.assertEqual("6.5.0", deploy.pointer.read().generation)

        deploy.generation.activate(built)
        self.assertEqual("6.6.0", deploy.pointer.read().generation)

    def test_a_sealed_generation_is_never_rebuilt(self) -> None:
        """Immutability keys on the record, so a sealed version is refused."""
        built = deploy.generation.build(
            "6.6.0",
            populate=lambda path: path.mkdir(parents=True),
            validate=lambda _path: None,
        )
        self.assertTrue(deploy.layout.is_sealed(built.path))

        with self.assertRaises(deploy.generation.GenerationError) as refused:
            deploy.generation.build(
                "6.6.0",
                populate=lambda path: path.mkdir(parents=True, exist_ok=True),
                validate=lambda _path: None,
            )
        self.assertIn("already installed", str(refused.exception))

    def test_activation_refuses_unvalidated_or_damaged_installation_state(
            self) -> None:
        """Activation cannot skip validation or overwrite an invalid selection."""
        incomplete = self._generation("6.6.0")
        with self.assertRaises(deploy.generation.GenerationError):
            deploy.generation.load("6.6.0")
        self.assertFalse(deploy.layout.current_path().exists())

        shutil.rmtree(incomplete)
        built = deploy.generation.build(
            "6.6.0",
            populate=lambda staging: staging.mkdir(parents=True),
            validate=lambda _staging: None,
        )
        deploy.layout.current_path().mkdir()
        with self.assertRaises(deploy.generation.GenerationError) as refused:
            deploy.generation.activate(built)
        self.assertIn("points outside versions", str(refused.exception))
        self.assertTrue(deploy.layout.current_path().is_dir())

    def test_relative_install_roots_and_sources_survive_neutral_subprocess_cwd(self) -> None:
        version = "9.9.8"
        wheel = self._package_wheel(version)
        base = Path(self.temporary.name).resolve()
        with contextlib.chdir(base):
            for explicit in (True, False):
                root = Path("explicit" if explicit else "environment")
                with self.subTest(explicit=explicit), mock.patch.dict(os.environ, {
                    deploy.layout.ENV_INSTALL_ROOT: str(root),
                    "UV_OFFLINE": "1",
                    "UV_PYTHON_DOWNLOADS": "never",
                }):
                    built = install_generation.install(
                        version, source=Path(wheel.name), root=root if explicit else None)
                    expected = base / root / "versions" / version
                    self.assertEqual(expected, built.path.resolve())
                    self.assertTrue(deploy.layout.is_sealed(expected))
                    install_generation.validate(built)
                    self.assertTrue(install_generation.executable(built).is_absolute())
                    install_generation._maintain(built)
                    inherited_root = install_generation._run(
                        [sys.executable, "-c",
                         "import os; print(os.environ['AGENTS_LIVE_INSTALL_ROOT'])"],
                        step="checking inherited installation root", capture=True)
                    self.assertEqual(str(base / root), inherited_root)

    def test_hidden_install_seam_builds_and_activates_an_exact_wheel(
            self) -> None:
        """The CLI boundary drives real uv staging and staged-CLI validation."""
        version = "9.9.9"
        wheel = self._package_wheel(version)
        completed = subprocess.run(
            [
                sys.executable,
                "-m",
                "agents_live.cli",
                "install-generation",
                version,
                "--from",
                str(wheel),
                "--install-root",
                str(self.root),
                "--activate",
            ],
            check=False,
            capture_output=True,
            text=True,
        )
        self.assertEqual(0, completed.returncode, completed.stderr)
        self.assertIn(
            f"built and activated generation {version}", completed.stdout)
        self.assertEqual(version, deploy.pointer.read().generation)
        installed = deploy.generation.load(version)
        self.assertEqual(
            install_generation.local_provenance(wheel),
            installed.provenance,
        )
        interpreter = (
            hostruntime.executable_dir(installed.path)
            / hostruntime.executable_filename(hostruntime.interpreter_name())
        )
        reported = subprocess.run(
            [
                str(interpreter),
                "-I",
                "-c",
                "from agents_live import __version__; print(__version__)",
            ],
            check=False,
            capture_output=True,
            text=True,
        )
        self.assertEqual(0, reported.returncode, reported.stderr)
        self.assertEqual(version, reported.stdout.strip())
        launcher = (
            hostruntime.executable_dir(installed.path)
            / hostruntime.executable_filename("agents-live")
        )
        launched = subprocess.run(
            [str(launcher), "--version"],
            check=False,
            capture_output=True,
            text=True,
        )
        self.assertEqual(0, launched.returncode, launched.stderr)
        self.assertEqual(f"agents-live {version}", launched.stdout.strip())

    def test_official_release_metadata_authenticates_exact_wheel_bytes(
            self) -> None:
        """The release API digest, not a configured index, authenticates bytes."""
        version = "9.8.7"
        content = b"exact wheel bytes"
        digest = hashlib.sha256(content).hexdigest()
        artifact_url = (
            "https://github.com/johnshew/agents-live/releases/download/"
            f"v{version}/agents_live-{version}-py3-none-any.whl"
        )
        metadata = json.dumps({
            "tag_name": f"v{version}",
            "draft": False,
            "prerelease": False,
            "assets": [{
                "name": f"agents_live-{version}-py3-none-any.whl",
                "state": "uploaded",
                "browser_download_url": artifact_url,
                "digest": f"sha256:{digest}",
                "size": len(content),
            }],
        }).encode()
        requested: list[str] = []

        class Response(io.BytesIO):
            def __init__(self, value: bytes, url: str):
                super().__init__(value)
                self.url = url

            def geturl(self) -> str:
                return self.url

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                self.close()

        def opener(request, **_kwargs):
            requested.append(request.full_url)
            if request.full_url.startswith(deploy.release_artifact.API_ROOT):
                return Response(metadata, "https://api.github.com/release")
            return Response(
                content,
                "https://release-assets.githubusercontent.com/artifact",
            )

        latest = deploy.release_artifact.resolve(opener=opener)
        artifact = deploy.release_artifact.resolve(version, opener=opener)
        self.assertEqual(artifact, latest)
        with deploy.release_artifact.verified_download(
                artifact, root=self.root, opener=opener) as wheel:
            self.assertEqual(content, wheel.read_bytes())
            self.assertEqual(artifact.name, wheel.name)
        self.assertEqual(
            [
                "https://api.github.com/repos/johnshew/agents-live/releases/latest",
                "https://api.github.com/repos/johnshew/agents-live/releases/"
                f"tags/v{version}",
                artifact_url,
            ],
            requested,
        )
        self.assertEqual([], list(self.root.glob(".artifact-*")))

    def test_explicit_prerelease_authenticates_only_prerelease_metadata(
            self) -> None:
        """A prerelease is opt-in and cannot be confused with a stable release."""
        version = "6.7.0.dev0+g7b01b2d"
        name = f"agents_live-{version}-py3-none-any.whl"
        artifact_url = (
            "https://github.com/johnshew/agents-live/releases/download/"
            f"v{version}/{name}"
        ).replace("+", "%2B")
        metadata = {
            "tag_name": f"v{version}",
            "draft": False,
            "prerelease": True,
            "assets": [{
                "name": name,
                "state": "uploaded",
                "browser_download_url": artifact_url,
                "digest": f"sha256:{'0' * 64}",
                "size": 1,
            }],
        }

        class Response(io.BytesIO):
            def __init__(self, prerelease: bool):
                metadata["prerelease"] = prerelease
                super().__init__(json.dumps(metadata).encode())

            def geturl(self) -> str:
                return "https://api.github.com/release"

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                self.close()

        artifact = deploy.release_artifact.resolve(
            version, opener=lambda *_args, **_kwargs: Response(True))
        self.assertEqual(version, artifact.version)
        self.assertEqual(artifact_url, artifact.url)
        with self.assertRaises(deploy.release_artifact.ReleaseArtifactError):
            deploy.release_artifact.resolve(
                version, opener=lambda *_args, **_kwargs: Response(False))

    def test_release_download_fails_closed_on_a_checksum_mismatch(self) -> None:
        """Corrupt bytes never reach uv or leave an installable partial artifact."""
        content = b"tampered"
        artifact = deploy.release_artifact.ReleaseArtifact(
            "9.8.7",
            "agents_live-9.8.7-py3-none-any.whl",
            "https://github.com/johnshew/agents-live/releases/download/"
            "v9.8.7/agents_live-9.8.7-py3-none-any.whl",
            "0" * 64,
            len(content),
        )

        class Response(io.BytesIO):
            def geturl(self) -> str:
                return "https://release-assets.githubusercontent.com/artifact"

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                self.close()

        with self.assertRaises(
                deploy.release_artifact.ReleaseArtifactError) as failed:
            with deploy.release_artifact.verified_download(
                    artifact,
                    root=self.root,
                    opener=lambda *_args, **_kwargs: Response(content)):
                self.fail("unverified bytes were yielded")
        self.assertIn("checksum mismatch", str(failed.exception))
        self.assertEqual([], list(self.root.glob(".artifact-*")))
        self.assertFalse(deploy.layout.current_path().exists())

    def test_verified_release_cli_builds_the_generation_from_a_local_wheel(
            self) -> None:
        """The network seam hands exact bytes to the landed generation builder."""
        version = "9.7.6"
        wheel = self._package_wheel(version)
        digest = hashlib.sha256(wheel.read_bytes()).hexdigest()
        artifact = deploy.release_artifact.ReleaseArtifact(
            version,
            wheel.name,
            "https://github.com/johnshew/agents-live/releases/download/"
            f"v{version}/{wheel.name}",
            digest,
            wheel.stat().st_size,
        )
        stdout = io.StringIO()
        with (
            mock.patch.object(
                deploy.release_artifact, "resolve", return_value=artifact),
            mock.patch.object(
                deploy.release_artifact,
                "verified_download",
                return_value=contextlib.nullcontext(wheel),
            ),
            mock.patch.dict(
                os.environ,
                {"UV_INDEX_URL": "http://127.0.0.1:9/simple"},
            ),
            mock.patch.object(
                sys,
                "argv",
                [
                    "agents-live install-release",
                    version,
                    "--install-root",
                    str(self.root),
                    "--activate",
                ],
            ),
            contextlib.redirect_stdout(stdout),
        ):
            code = install_release.main()
        self.assertEqual(0, code)
        self.assertIn(f"sha256:{digest}", stdout.getvalue())
        self.assertEqual(version, deploy.pointer.read().generation)
        installed = deploy.generation.load(version)
        self.assertEqual(
            deploy.generation.Provenance("github-release", wheel.name, digest),
            installed.provenance,
        )
        launcher = (
            hostruntime.executable_dir(installed.path)
            / hostruntime.executable_filename("agents-live")
        )
        launched = subprocess.run(
            [str(launcher), "--version"],
            check=False,
            capture_output=True,
            text=True,
        )
        self.assertEqual(0, launched.returncode, launched.stderr)
        self.assertEqual(f"agents-live {version}", launched.stdout.strip())
        self.assertIn(
            f"stable command: {deploy.layout.command_path()}", stdout.getvalue())
        self.assertEqual(
            deploy.ownership.SELF, deploy.ownership.read_record())

        with (
            mock.patch.object(
                deploy.release_artifact, "resolve", return_value=artifact),
            mock.patch.object(
                deploy.release_artifact, "verified_download") as download,
            mock.patch.object(
                sys,
                "argv",
                [
                    "agents-live install-release",
                    version,
                    "--install-root",
                    str(self.root),
                    "--activate",
                ],
            ),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            code = install_release.main()
        self.assertEqual(0, code)
        download.assert_not_called()

    def test_verified_release_refuses_a_damaged_existing_generation(self) -> None:
        """Matching provenance cannot authorize a payload that no longer runs."""
        version = "9.7.5"
        wheel = self._package_wheel(version)
        digest = hashlib.sha256(wheel.read_bytes()).hexdigest()
        artifact = deploy.release_artifact.ReleaseArtifact(
            version,
            wheel.name,
            "https://github.com/johnshew/agents-live/releases/download/"
            f"v{version}/{wheel.name}",
            digest,
            wheel.stat().st_size,
        )
        provenance = deploy.generation.Provenance(
            "github-release", wheel.name, digest)
        built = install_generation.install(
            version, source=wheel, root=self.root, provenance=provenance)
        self._activate_generation("6.5.0")
        install_generation.executable(built).unlink()

        stderr = io.StringIO()
        with (
            mock.patch.object(
                deploy.release_artifact, "resolve", return_value=artifact),
            mock.patch.object(
                deploy.release_artifact, "verified_download") as download,
            mock.patch.object(
                sys,
                "argv",
                [
                    "agents-live install-release",
                    version,
                    "--install-root",
                    str(self.root),
                    "--activate",
                ],
            ),
            contextlib.redirect_stderr(stderr),
        ):
            code = install_release.main()

        self.assertEqual(1, code)
        self.assertIn("is damaged: missing launcher", stderr.getvalue())
        self.assertEqual("6.5.0", deploy.pointer.read().generation)
        download.assert_not_called()

    def test_failed_path_exposure_rolls_back_active_generation_ownership(
            self) -> None:
        """Activation does not half-land when the host refuses PATH.

        Exposure is the last irreversible-looking step, and a host that
        refuses it would otherwise leave a selected generation recorded
        as self-managed but unreachable by name.
        """
        version = "9.7.6"
        wheel = self._package_wheel(version)
        with (
            mock.patch.object(
                install_release, "_expose_command_root",
                side_effect=OSError("registry refused")),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            code = install_release.main(
                [version, "--activate", "--wheel", str(wheel)])

        self.assertEqual(1, code)
        self.assertEqual(deploy.pointer.MISSING, deploy.pointer.status()[1])
        self.assertIsNone(deploy.ownership.read_record())
        self.assertEqual((version,), deploy.layout.installed_generations())

    def test_processes_on_the_active_generation_do_not_block_an_upgrade(
            self) -> None:
        """Upgrade stops being refusable, which is the operator payoff.

        A watcher holding the active generation keeps executing it and
        hands off at its next idle version check (#188). A process
        holding the *target* directory is different: staging would
        rewrite a directory that is executing, which is the failure this
        model exists to remove.
        """
        running = deploy.plan.plan_activation(
            target="6.6.0", current="6.5.0",
            holders={"6.5.0": ("watcher 'nightly' (pid 4242)",)})
        self.assertTrue(running.ok)
        self.assertEqual((), running.quiesce)
        self.assertTrue(any("6.5.0" in note for note in running.notes))

        reinstalling = deploy.plan.plan_activation(
            target="6.6.0", current="6.5.0",
            holders={"6.6.0": ("dashboard on port 8080 (pid 77)",)})
        self.assertFalse(reinstalling.ok)
        self.assertIn("dashboard on port 8080", reinstalling.refusal)

    def test_the_collector_keeps_the_rollback_and_never_removes_what_runs(
            self) -> None:
        """A collector that races an activation is the expensive bug.

        The active generation is what every launcher resolves to, the
        retained previous one is the rollback, and a held one is
        executing - on Windows its removal would half-finish.
        """
        collectable = deploy.plan.collectable(
            ("6.3.0", "6.4.0", "6.5.0", "6.6.0"),
            active="6.6.0",
            held={"6.3.0": ("watcher 'nightly' (pid 4242)",)},
            order=("6.3.0", "6.4.0", "6.5.0", "6.6.0"))
        self.assertEqual(("6.4.0",), collectable)
        self.assertEqual(
            (), deploy.plan.collectable(("6.6.0",), active="6.6.0"))

    def test_generation_collection_removes_only_unheld_expired_versions(
            self) -> None:
        for name in ("6.3.0", "6.4.0", "6.5.0", "6.6.0"):
            self._activate_generation(name)

        removed = deploy.generation.collect(
            held={"6.3.0": ("process 4242",)})

        self.assertEqual(("6.4.0",), removed)
        self.assertEqual(
            ("6.3.0", "6.5.0", "6.6.0"),
            deploy.layout.installed_generations(),
        )

    def test_generation_removal_refuses_active_or_held_versions(self) -> None:
        self._activate_generation("6.5.0")
        self._activate_generation("6.6.0")

        with self.assertRaisesRegex(
                deploy.generation.GenerationError, "active"):
            deploy.generation.remove("6.6.0")
        with self.assertRaisesRegex(
                deploy.generation.GenerationError, "process 4242"):
            deploy.generation.remove("6.5.0", held=("process 4242",))

        deploy.generation.remove("6.5.0")
        self.assertEqual(("6.6.0",), deploy.layout.installed_generations())

    def test_generation_pruning_discovers_live_runs_without_caller_hints(self) -> None:
        for name in ("6.3.0", "6.4.0", "6.5.0", "6.6.0"):
            self._activate_generation(name)
        command = subprocess.list2cmdline([
            str(deploy.layout.generation_dir("6.3.0") / "bin" / "python"),
            "-m", "agents_live.cli", "run", "sample",
        ])
        with mock.patch.object(hostruntime, "process_command_lines", return_value=[
            (os.getpid(), "synthetic collector process"), (4242, command),
        ]):
            self.assertEqual(("6.4.0",), deploy.generation.collect())
            with self.assertRaisesRegex(deploy.generation.GenerationError, "process 4242"):
                deploy.generation.remove("6.3.0")
            self.assertEqual(
                ("6.3.0", "6.5.0", "6.6.0"), deploy.layout.installed_generations())
        with mock.patch.object(hostruntime, "process_command_lines", return_value=[
            (os.getpid(), "synthetic collector process"),
        ]):
            deploy.generation.remove("6.3.0")
        self.assertEqual(("6.5.0", "6.6.0"), deploy.layout.installed_generations())

    def test_generation_pruning_fails_closed_when_process_inventory_is_unavailable(self) -> None:
        self._activate_generation("6.5.0")
        self._activate_generation("6.6.0")
        for inventory in ([], OSError("inventory unavailable")):
            with self.subTest(inventory=inventory):
                patch = (mock.patch.object(hostruntime, "process_command_lines",
                                           side_effect=inventory)
                         if isinstance(inventory, OSError) else
                         mock.patch.object(hostruntime, "process_command_lines",
                                           return_value=inventory))
                with patch:
                    with self.assertRaisesRegex(deploy.generation.GenerationError, "process inventory"):
                        deploy.generation.remove("6.5.0")
                    with self.assertRaisesRegex(deploy.generation.GenerationError, "process inventory"):
                        deploy.generation.collect(retain=0)
                self.assertEqual(("6.5.0", "6.6.0"), deploy.layout.installed_generations())

    def test_generation_collection_rechecks_processes_before_removing_each_version(self) -> None:
        self._activate_generation("6.5.0")
        self._activate_generation("6.6.0")
        collector = (os.getpid(), "synthetic collector process")
        command = subprocess.list2cmdline([
            str(deploy.layout.generation_dir("6.5.0") / "bin" / "python"),
            "-m", "agents_live.cli", "run", "sample",
        ])
        with mock.patch.object(hostruntime, "process_command_lines", side_effect=[
            [collector], [collector, (4242, command)],
        ]):
            with self.assertRaisesRegex(deploy.generation.GenerationError, "process 4242"):
                deploy.generation.collect(retain=0)
        self.assertEqual(("6.5.0", "6.6.0"), deploy.layout.installed_generations())

    def test_every_way_a_deployment_can_stop_half_way_has_an_answer(
            self) -> None:
        """#369 asks for the failure semantics, not a best effort.

        A state with no stated recovery is one an operator meets for the
        first time on a broken host.
        """
        for state_name in deploy.plan.states():
            with self.subTest(state=state_name):
                found = deploy.plan.recovery(state_name)
                self.assertIsNotNone(found)
                self.assertTrue(found.action and found.detail)
        self.assertEqual("verify", deploy.plan.recovery("activated").action)
        self.assertEqual("rollback", deploy.plan.recovery("unverified").action)
        self.assertEqual(
            "discard", deploy.plan.recovery("staging").action)
        self.assertIsNone(deploy.plan.recovery("invented-state"))

    def test_self_managed_upgrade_switches_generations_through_current(
            self) -> None:
        """Upgrade changes only current and retains the old generation."""
        old = deploy.generation.build(
            "9.7.5",
            populate=lambda staging: staging.mkdir(parents=True),
            validate=lambda _staging: None,
        )
        deploy.generation.activate(old)
        deploy.ownership.write_record(deploy.ownership.SELF)
        wheel = self._package_wheel("9.7.6")
        self.assertEqual(0, upgrade._upgrade_self_managed(wheel))
        self.assertEqual("9.7.6", deploy.pointer.read().generation)
        self.assertEqual(
            ("9.7.5", "9.7.6"), deploy.layout.installed_generations())
        installed = deploy.generation.load("9.7.6")
        self.assertEqual("local-artifact", installed.provenance.channel)
        self.assertEqual(
            hashlib.sha256(wheel.read_bytes()).hexdigest(),
            installed.provenance.sha256,
        )
        self.assertEqual(
            installed.path.resolve(), deploy.layout.current_path().resolve())

        self.assertEqual(0, upgrade._upgrade_self_managed(wheel))
        self.assertEqual(
            ("9.7.5", "9.7.6"), deploy.layout.installed_generations())

    def test_doctor_validates_current_commands_and_generation(self) -> None:
        """Ownership alone is not health when a generated command is gone."""
        wheel = self._package_wheel("9.7.6")
        built = install_generation.install("9.7.6", source=wheel, root=self.root)
        deploy.generation.activate(built)
        deploy.ownership.write_record(deploy.ownership.SELF)
        installation = deploy.ownership.describe(
            executable=hostruntime.executable_dir(built.path)
            / hostruntime.executable_filename("python"))

        with mock.patch.object(
                deploy.ownership, "describe", return_value=installation):
            healthy = doctor._installation_check()
            deploy.layout.command_path("al").unlink()
            damaged = doctor._installation_check()

        self.assertTrue(healthy["ok"])
        self.assertIn("current selection", healthy["detail"])
        self.assertFalse(damaged["ok"])
        self.assertIn("missing stable command", damaged["detail"])

    def test_self_managed_uninstall_removes_the_owned_root(self) -> None:
        """The self-managed channel never delegates removal to uv."""
        marker = self.root / "versions" / "9.7.6" / "installed"
        marker.parent.mkdir(parents=True)
        marker.write_text("yes", encoding="utf-8")

        with (
            mock.patch.object(uninstall, "_remove_command_exposure"),
            mock.patch.object(
                uninstall.hostruntime, "id", return_value=hostruntime.LINUX),
        ):
            self.assertTrue(uninstall._remove_self_managed(self.root))

        self.assertFalse(self.root.exists())

    def test_self_managed_uninstall_sweeps_the_owned_root(self) -> None:
        """Watchers and triggers are addressed to the tree being removed."""
        self._activate_generation("9.7.6")
        deploy.ownership.write_record(deploy.ownership.SELF)
        installation = deploy.ownership.describe(
            executable=self.root / "versions" / "9.7.6" / "bin" / "python")
        swept: list[Path | None] = []
        host = mock.Mock()
        host.supervisor.owned.return_value = []
        host.trigger_store.clear.return_value = 0

        with (
            mock.patch.object(
                uninstall.deploy.ownership, "describe",
                return_value=installation),
            mock.patch.object(
                uninstall, "_stop_own_watchers",
                side_effect=lambda environment: swept.append(environment) or []),
            mock.patch.object(
                uninstall, "_sweep_triggers",
                side_effect=swept.append),
            mock.patch.object(uninstall.runtime, "current", return_value=host),
            mock.patch.object(uninstall.completions, "remove", return_value=[]),
            mock.patch.object(
                uninstall.hostruntime, "id", return_value=hostruntime.LINUX),
            mock.patch.object(
                uninstall, "_remove_self_managed", return_value=True),
        ):
            self.assertEqual(0, uninstall.main([]))

        self.assertEqual([self.root, self.root], swept)


class TestCrossModuleAgreements(unittest.TestCase):
    def test_numbered_attempt_retry_preserves_build_and_defers_tag(self):
        script = runpy.run_path(str(REPOSITORY / "tools" / "release.py"))
        prepare = script["prepare_attempt"]
        scope = prepare.__globals__
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            project = root / "pyproject.toml"
            package = root / "package.py"
            version_file = root / "VERSION"
            changelog = root / "changelog.md"
            project.write_text('version = "1.2.2"\n')
            package.write_text('__version__ = "1.2.2"\n')
            version_file.write_text("1.2.2\n")
            changelog.write_text("## Unreleased\n\n- fix: Correct behavior.\n")
            workflow = root / ".github" / "workflows" / "test.yml"
            workflow.parent.mkdir(parents=True)
            workflow.write_text("name: Test\n")

            def git(*arguments):
                return subprocess.run(["git", *arguments], cwd=root, check=True,
                                      capture_output=True, text=True).stdout.strip()

            git("init", "-b", "main")
            git("config", "user.name", "Test")
            git("config", "user.email", "test@example.invalid")
            git("add", ".")
            git("commit", "-m", "fixture")
            source = git("rev-parse", "HEAD")
            origin = root / ".git" / "test-origin.git"
            subprocess.run(["git", "init", "--bare", str(origin)], check=True, capture_output=True)
            git("remote", "add", "origin", str(origin))
            record = {"id": "1.2.3rc1", "version": "1.2.3rc1", "target": "1.2.3",
                      "source_commit": source, "kind": "rc",
                      "branch": "release/v1.2.3rc1-candidate"}
            git("switch", "-c", record["branch"])
            builds = []
            ready = False

            def run(command, **_kwargs):
                if command[:2] == ["uv", "version"]:
                    project.write_text(f'version = "{command[2]}"\n')
                elif "--build-artifacts" in command:
                    builds.append(command)
                    dist = root / "dist"
                    dist.mkdir(exist_ok=True)
                    for name in ("agents_live-1.2.3rc1-py3-none-any.whl",
                                 "agents_live-1.2.3rc1.tar.gz", "install.ps1", "install.sh"):
                        (dist / name).write_bytes(name.encode())
                elif command == ["ready"]:
                    if not ready:
                        raise script["ReleaseError"]("readiness failed")
                else:
                    return git(*command[1:])
                return ""

            (root / ".git" / "info" / "exclude").write_text("dist/\n")
            with mock.patch.dict(scope, {
                "ROOT": root, "PYPROJECT": project, "VERSION_FILES": (package, version_file),
                "CHANGELOG": changelog, "RELEASE_FILES": (project, package, version_file, changelog),
                "ACTIVE_ATTEMPT": record, "_git": git, "_run": run,
                "_gate_commands": lambda: [["build", "--build-artifacts"], ["ready"]],
            }):
                with self.assertRaisesRegex(script["ReleaseError"], "readiness failed"), \
                        contextlib.redirect_stdout(io.StringIO()) as failed_output:
                    prepare()
                self.assertRegex(
                    failed_output.getvalue(),
                    r"failed .*other: ready \(ReleaseError: readiness failed\)")
                original = script["_candidate_wheel"](record["version"]).read_bytes()
                self.assertEqual("rc/1.2.3rc1", git("tag", "--list"))
                self.assertIn("refs/tags/rc/1.2.3rc1", git("ls-remote", "--tags", "origin"))
                self.assertIn("## Unreleased\n\n- fix:", changelog.read_text())
                ready = True
                prepare()
                timings = json.loads(script["_preparation_path"](record["version"])
                                     .read_text(encoding="utf-8"))["stage_timings"]
                self.assertEqual("warm", timings["path"])
                self.assertEqual(
                    [("artifact build", "reused"), ("ready", "passed")],
                    [(stage["name"], stage["outcome"]) for stage in timings["stages"]])
                self.assertIn("immutable artifacts", timings["stages"][0]["reason"])
                with contextlib.redirect_stdout(io.StringIO()) as reused_output:
                    prepare()
                self.assertIn("reused", reused_output.getvalue())
                self.assertIn("exact preparation receipt is valid", reused_output.getvalue())
                self.assertEqual(1, len(builds))
                self.assertEqual(original, script["_candidate_wheel"](record["version"]).read_bytes())
                script["_candidate_wheel"](record["version"]).write_bytes(b"changed")
                with self.assertRaises(script["ReleaseError"]):
                    prepare()
                self.assertEqual(1, len(builds))
                self.assertEqual("rc/1.2.3rc1", git("tag", "--list"))

    def test_release_stage_timer_distinguishes_ran_reused_and_failed(self):
        script = runpy.run_path(str(REPOSITORY / "tools" / "release.py"))
        ticks = iter([0.0, 1.0, 3.5, 3.5, 3.75, 4.0, 10.0, 10.0])
        timer = script["StageTimer"](clock=lambda: next(ticks))
        with timer.stage("seam tests", "source checks"):
            pass
        with timer.stage("artifact build", "build") as entry:
            timer.reuse(entry, "retained build record matches")
        with self.assertRaises(ValueError), timer.stage("readiness", "package checks"):
            raise ValueError("port closed")
        record = timer.record()
        self.assertEqual(1, record["schema"])
        self.assertEqual("warm", record["path"])
        self.assertEqual(10.0, record["total_seconds"])
        self.assertEqual(
            [("seam tests", "passed", 2.5, None),
             ("artifact build", "reused", 0.25, "retained build record matches"),
             ("readiness", "failed", 6.0, "ValueError: port closed")],
            [(stage["name"], stage["outcome"], stage["seconds"], stage.get("reason"))
             for stage in record["stages"]])
        cold = script["StageTimer"](clock=iter([0.0, 0.0, 1.0, 1.0, 1.0]).__next__)
        with cold.stage("artifact build", "build"):
            pass
        self.assertEqual("cold", cold.record()["path"])
        self.assertIn("cold path", cold.summary("Stages"))
        self.assertEqual(("behavior tests", "source checks"), script["_gate_stage"](
            ["uv", "run", "--with-editable", ".", "--script", "tests/test_behaviors.py"]))
        self.assertEqual(("packaged dashboard readiness", "package checks"), script["_gate_stage"](
            ["uv", "run", "--script", "C:\\evidence\\validators\\abc\\dashboard-readiness.py"]))

    def test_final_attempt_requires_rc_approval_before_tag(self):
        script = runpy.run_path(str(REPOSITORY / "tools" / "release.py"))
        finalize = script["finalize_attempt"]
        scope = finalize.__globals__
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)

            def git(*arguments):
                if arguments[0] == "ls-remote":
                    return ""
                return subprocess.run(["git", *arguments], cwd=root, check=True,
                                      capture_output=True, text=True).stdout.strip()

            git("init", "-b", "main")
            git("config", "user.name", "Test")
            git("config", "user.email", "test@example.invalid")
            (root / "source").write_text("source")
            git("add", ".")
            git("commit", "-m", "fixture")
            preparation = root / ".git" / "preparation.json"
            preparation.write_text('{"version":"1.2.3"}')
            acceptance = root / ".git" / "approval.json"
            accepted = False

            def check_acceptance(_version):
                if not accepted:
                    raise script["ReleaseError"]("developer RC approval missing")
                return {}

            record = {"id": "1.2.3-final-1", "target": "1.2.3", "kind": "final",
                      "version": "1.2.3", "source_commit": git("rev-parse", "HEAD")}
            with mock.patch.dict(scope, {
                "ROOT": root, "ACTIVE_ATTEMPT": record, "_git": git,
                "_run": lambda command, **_kwargs: git(*command[1:]),
                "_check_attempt_checkout": lambda: None,
                "_check_preparation": lambda _version: {},
                "_check_candidate_acceptance": check_acceptance,
                "_preparation_path": lambda _version: preparation,
                "_publication_decision_path": lambda _version: acceptance,
            }):
                with self.assertRaisesRegex(script["ReleaseError"], "RC approval"):
                    finalize()
                self.assertEqual("", git("tag", "--list"))
                acceptance.write_text('{"accepted":true}')
                accepted = True
                finalize()
                tag_object = git("rev-parse", "v1.2.3")
                finalize()
                self.assertEqual(tag_object, git("rev-parse", "v1.2.3"))
                self.assertEqual("tag", git("cat-file", "-t", "v1.2.3"))
                acceptance.write_text('{"accepted":true,"changed":true}')
                with self.assertRaisesRegex(script["ReleaseError"], "identity changed"):
                    finalize()
                scope["ACTIVE_ATTEMPT"] = {**record, "kind": "rc", "version": "1.2.3rc2"}
                with self.assertRaises(script["ReleaseError"]):
                    finalize()

    def test_final_publication_guard_uses_cycle_branch(self):
        script = runpy.run_path(str(REPOSITORY / "tools" / "release.py"))
        check = script["_check_publish_state"]
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            remote = root / "remote.git"
            checkout = root / "checkout"
            subprocess.run(["git", "init", "--bare", str(remote)], check=True,
                           capture_output=True)
            checkout.mkdir()

            def git(*arguments):
                return subprocess.run(["git", *arguments], cwd=checkout, check=True,
                                      capture_output=True, text=True).stdout.strip()

            git("init", "-b", "main")
            git("config", "user.name", "Test")
            git("config", "user.email", "test@example.invalid")
            git("remote", "add", "origin", str(remote))
            (checkout / "source").write_text("accepted source")
            git("add", ".")
            git("commit", "-m", "source")
            source = git("rev-parse", "HEAD")
            git("push", "origin", "HEAD:refs/heads/release/1.2.3")
            (checkout / "source").write_text("newer main runtime")
            git("commit", "-am", "new development")
            git("push", "origin", "main")
            git("switch", "-c", "final", source)
            (checkout / "version").write_text("1.2.3")
            git("add", ".")
            git("commit", "-m", "final metadata")
            git("tag", "-a", "v1.2.3", "-m", "final")
            with mock.patch.dict(check.__globals__, {
                "ACTIVE_ATTEMPT": {"source_commit": source},
                "_check_finalization": lambda _version: None,
                "_cycle_configuration": lambda: {"branch": "release/1.2.3"},
                "_git": git,
                "_run": lambda command: git(*command[1:]),
            }):
                self.assertTrue(check("1.2.3"))
                git("push", "--atomic", "origin", "HEAD:refs/heads/release/1.2.3", "v1.2.3")
                self.assertFalse(check("1.2.3"))
                git("switch", "-c", "concurrent")
                (checkout / "other").write_text("concurrent change")
                git("add", ".")
                git("commit", "-m", "concurrent")
                git("push", "origin", "HEAD:refs/heads/release/1.2.3")
                git("switch", "final")
                with self.assertRaisesRegex(script["ReleaseError"], "release/1.2.3 changed"):
                    check("1.2.3")

    def test_installed_attempt_refuses_same_version_different_bytes(self):
        script = runpy.run_path(str(REPOSITORY / "tools" / "release.py"))
        check = script["_check_installed_attempt"]
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            wheel = root / "candidate.whl"
            wheel.write_bytes(b"accepted build")
            record = root / "versions" / "1.2.3" / "generation.json"
            record.parent.mkdir(parents=True)
            with mock.patch.dict(check.__globals__, {"_install_root": lambda: root}):
                for digest in ("0" * 64, script["_sha256"](wheel)):
                    record.write_text(json.dumps({"provenance": {"sha256": digest}}))
                    if digest.startswith("0"):
                        with self.assertRaisesRegex(script["ReleaseError"], "different bytes"):
                            check("1.2.3", wheel)
                    else:
                        check("1.2.3", wheel)
                record.write_text("{}")
                with self.assertRaisesRegex(script["ReleaseError"], "provenance"):
                    check("1.2.3", wheel)

    def test_rc_approval_promotes_without_functional_retesting_and_retries(self):
        script = runpy.run_path(str(REPOSITORY / "tools" / "release.py"))
        scope = script["prepare_attempt"].__globals__
        with tempfile.TemporaryDirectory() as temporary:
            alias = Path(temporary) / "path-alias"
            alias.mkdir()
            root = alias / ".."
            project = root / "pyproject.toml"
            package = root / "package.py"
            version_file = root / "VERSION"
            changelog = root / "changelog.md"
            project.write_text('version = "1.2.2"\n')
            package.write_text('__version__ = "1.2.2"\n')
            version_file.write_text("1.2.2\n")
            changelog.write_text("## Unreleased\n\n- fix: Correct behavior.\n")
            workflow = root / ".github" / "workflows" / "test.yml"
            workflow.parent.mkdir(parents=True)
            workflow.write_text("name: Test\n")
            manifest = root / ".github" / "release-cycles.toml"
            manifest.write_text('schema = 2\ndefault_cycle = "1.2.3"\n[cycles."1.2.3"]\nbranch = "main"\n')
            (root / "tools").mkdir()
            for name in ("release.py", "release-report.py", "candidate-operational.py"):
                shutil.copy2(REPOSITORY / "tools" / name, root / "tools" / name)

            def git(*arguments):
                return subprocess.run(["git", *arguments], cwd=root, check=True,
                                      capture_output=True, text=True).stdout.strip()

            git("init", "-b", "main")
            git("config", "user.name", "Test")
            git("config", "user.email", "test@example.invalid")
            git("add", ".")
            git("commit", "-m", "fixture")
            source = git("rev-parse", "HEAD")
            (root / ".git" / "info" / "exclude").write_text("dist/\n")
            origin = root / ".git" / "test-origin.git"
            subprocess.run(["git", "init", "--bare", str(origin)], check=True, capture_output=True)
            git("remote", "add", "origin", str(origin))

            def run(command, **_kwargs):
                if command in script["_gate_commands"]() and "--build-artifacts" not in command:
                    if "tools/pre-release-audit.py" not in command:
                        self.assertEqual("rc", scope["ACTIVE_ATTEMPT"]["kind"])
                elif "--hello-world" in command:
                    self.assertEqual("rc", scope["ACTIVE_ATTEMPT"]["kind"])
                    wheel = Path(command[command.index("--hello-world") + 1])
                    output = Path(command[command.index("--output") + 1])
                    output.write_text(json.dumps({
                        "ok": True, "mode": "isolated-copilot", "provider": "copilot",
                        "version": scope["ACTIVE_ATTEMPT"]["version"],
                        "wheel_sha256": hashlib.sha256(wheel.read_bytes()).hexdigest(),
                        "runs": [{"agent": "hello-world", "run_id": "a" * 32,
                                  "list_cost_usd": 0.01}],
                    }))
                elif command[:2] == ["uv", "version"]:
                    project.write_text(f'version = "{command[2]}"\n')
                elif "--build-artifacts" in command:
                    dist = root / "dist"
                    dist.mkdir(exist_ok=True)
                    version = scope["ACTIVE_ATTEMPT"]["version"]
                    for name in (f"agents_live-{version}-py3-none-any.whl",
                                 f"agents_live-{version}.tar.gz", "install.ps1", "install.sh"):
                        (dist / name).write_bytes((scope["ACTIVE_ATTEMPT"]["id"] + name).encode())
                else:
                    return git(*command[1:])
                return ""

            with mock.patch.dict(scope, {
                "ROOT": root, "PYPROJECT": project, "VERSION_FILES": (package, version_file),
                "CHANGELOG": changelog, "RELEASE_FILES": (project, package, version_file, changelog),
                "_git": git, "_run": run,
                "_installed_version": lambda: "1.2.2",
                "_installed_all_json": lambda _command: {"ok": True},
            }):
                accepted_rc = None
                final_paths = []
                for identifier in ("1.2.3rc1", "1.2.3rc2", "1.2.3-final-1", "1.2.3-final-2"):
                    git("switch", "main")
                    shutil.rmtree(root / "dist", ignore_errors=True)
                    kind = "rc" if "rc" in identifier else "final"
                    record = {"schema": 1, "id": identifier, "target": "1.2.3",
                              "version": identifier if kind == "rc" else "1.2.3", "kind": kind,
                              "source_commit": source, "branch": f"release/v{identifier}-candidate",
                              "accepted_rc": accepted_rc}
                    if kind == "final":
                        rc_path = script["_cycle_directory"]("1.2.3") / accepted_rc / "approval.json"
                        record["rc_approval_sha256"] = script["_sha256"](rc_path)
                    scope["ACTIVE_ATTEMPT"] = record
                    script["_write_once"](script["_attempt_path"]() / "attempt.json", record)
                    git("switch", "-c", record["branch"])
                    script["prepare_attempt"]()
                    self.assertEqual("", git("tag", "--list", "v*"))
                    if kind == "rc":
                        self.assertIn(f"rc/{identifier}", git("tag", "--list").splitlines())
                        self.assertIn(f"refs/tags/rc/{identifier}",
                                      git("ls-remote", "--tags", "origin"))
                    if identifier in ("1.2.3rc1", "1.2.3-final-1"):
                        if kind == "final":
                            final_paths.append(script["_candidate_wheel"]("1.2.3"))
                        script["reject_attempt"]("RC behavior rejected" if kind == "rc" else "packaging attempt abandoned")
                        with self.assertRaisesRegex(script["ReleaseError"], "rejected"):
                            script["_load_attempt"](identifier)
                        continue
                    version = record["version"]
                    if kind == "final":
                        final_paths.append(script["_candidate_wheel"](version))
                        self.assertIn("## 1.2.3 -", changelog.read_text())
                        self.assertFalse(script["_acceptance_path"](version).exists())
                    if kind == "rc":
                        with mock.patch.dict(scope, {
                            "_installed_run": mock.Mock(side_effect=AssertionError("local runtime accessed")),
                        }):
                            script["accept_isolated"](None)
                        receipt = json.loads(script["_acceptance_path"](version).read_text())
                        self.assertEqual("isolated-copilot", receipt["mode"])
                        self.assertEqual([], receipt["started_watchers"])
                        for invalid_cost in (None, True, -1, 0, float("inf"), float("nan")):
                            invalid = json.loads(json.dumps(receipt))
                            invalid["probe"]["runs"][0]["list_cost_usd"] = invalid_cost
                            with self.assertRaises(script["ReleaseError"]):
                                script["_check_isolated_acceptance"](invalid)
                        invalid = json.loads(json.dumps(receipt))
                        invalid["probe"]["wheel_sha256"] = "f" * 64
                        with self.assertRaises(script["ReleaseError"]):
                            script["_check_isolated_acceptance"](invalid)
                    script["_retained_preparation"](record, accepted=kind == "rc")
                    cycle_directory = script["_cycle_directory"]("1.2.3")
                    evidence = script["_evidence_identity"]()
                    with mock.patch.dict(scope, {
                        "ROOT": root / "another-worktree",
                        "_cycle_directory": lambda _target: cycle_directory,
                        "_evidence_identity": lambda: evidence,
                    }):
                        script["_retained_preparation"](record, accepted=kind == "rc")
                    if kind == "rc":
                        accepted_rc = identifier
                        with self.assertRaisesRegex(script["ReleaseError"], "restoration baseline"):
                            script["reject_attempt"]("missing live baseline must refuse rejection")
                        git("switch", "main")
                        manifest.write_text(manifest.read_text() + (
                            '[cycles."1.2.3".approval]\ndecision = "approved"\n'
                            f'attempt = "{identifier}"\nwheel_sha256 = "{receipt["wheel_sha256"]}"\n'
                            f'commit = "{source}"\ndecided_on = "2026-09-14"\n'))
                        git("add", ".github/release-cycles.toml")
                        git("commit", "-m", "approve accepted source")
                        source = git("rev-parse", "HEAD")
                        decision = script["_approved_rc"](record)
                        for key, value in (("attempt", "1.2.3rc1"), ("commit", "f" * 40),
                                           ("wheel_sha256", "f" * 64), ("decided_on", None)):
                            approval = {**decision, key: value}
                            if value is None:
                                del approval[key]
                            with self.subTest(approval=key), mock.patch.dict(scope, {
                                "_cycle_configuration": lambda target=None: {"approval": approval},
                            }), self.assertRaises(script["ReleaseError"]):
                                script["_approved_rc"](record)
                        script["_write_once"](cycle_directory / identifier / "approval.json", decision)
                    else:
                        local_runtime = mock.Mock(side_effect=AssertionError(
                            "finalization and publication must not access the local runtime"))
                        runtime_guards = {name: local_runtime for name in (
                            "_install_root", "_installed_cli", "_installed_run",
                            "_installed_version", "_installed_all_json", "_installed_json",
                            "accept_isolated", "_run_candidate_operational_acceptance", "run_gates",
                        )}
                        with mock.patch.dict(scope, runtime_guards):
                            script["finalize_attempt"]()
                            script["_check_finalization"](version)
                        self.assertEqual("tag", git("cat-file", "-t", "v1.2.3"))
                        uploaded = {}
                        publication_commands = []

                        def publish_command(command, **_kwargs):
                            publication_commands.append(command)
                            if command[:3] == ["gh", "release", "view"]:
                                return json.dumps({"assets": [
                                    {"name": name, "digest": "sha256:" + hashlib.sha256(data).hexdigest()}
                                    for name, data in uploaded.items()]})
                            if command[:3] == ["gh", "release", "upload"]:
                                asset = Path(command[-1])
                                self.assertNotIn(asset.name, uploaded)
                                uploaded[asset.name] = asset.read_bytes()
                            return ""

                        process = mock.Mock(run=mock.Mock(return_value=subprocess.CompletedProcess(
                            ["gh"], 1, stdout="", stderr="not found")))
                        with mock.patch.dict(scope, {
                            "_require_tools": lambda: None, "_check_publish_state": lambda _version: True,
                            "_cycle_configuration": lambda *_args: {"branch": "release/1.2.3", "approval": decision},
                            "_release_notes": lambda _version: "Accepted stable release notes.",
                            "_run": publish_command, "subprocess": process,
                        }):
                            script["publish"]()
                            pushes = [command for command in publication_commands
                                      if command[:2] == ["git", "push"]]
                            self.assertEqual(1, len(pushes))
                            self.assertIn(f"{git('rev-parse', 'HEAD')}:refs/heads/release/1.2.3", pushes[0])
                            self.assertFalse(any(argument.endswith(":refs/heads/main")
                                                 for argument in pushes[0]))
                            self.assertEqual(final_paths[-1].read_bytes(), uploaded[final_paths[-1].name])
                            self.assertIn("release-evidence.json", uploaded)
                            self.assertTrue(any("--draft=false" in command for command in publication_commands))
                            process.run.return_value = subprocess.CompletedProcess(
                                ["gh"], 0, stdout=json.dumps({"isDraft": True}), stderr="")
                            publication_commands.clear()
                            script["publish"]()
                            self.assertFalse(any("upload" in command for command in publication_commands))
                            uploaded[final_paths[-1].name] = b"unexpected draft replacement"
                            publication_commands.clear()
                            with self.assertRaisesRegex(script["ReleaseError"], "never replace"):
                                script["publish"]()
                            self.assertFalse(any("--draft=false" in command for command in publication_commands))
                self.assertNotEqual(final_paths[0], final_paths[1])
                self.assertNotEqual(final_paths[0].read_bytes(), final_paths[1].read_bytes())
                self.assertTrue(final_paths[0].exists())
                rows = {row["attempt"]: row["state"] for row in script["cycle_status"]()}
                self.assertEqual({"1.2.3rc1": "rejected", "1.2.3rc2": "accepted",
                                  "1.2.3-final-1": "rejected", "1.2.3-final-2": "finalized"}, rows)
                report = runpy.run_path(str(root / "tools" / "release-report.py"))
                reported = {row["attempt"]: row["state"] for row in
                            report["_local_attempts"](script["_cycle_configuration"]("1.2.3"))}
                self.assertEqual(rows, reported)
                self.assertNotEqual("invalid-evidence", reported["1.2.3-final-2"])
                final_paths[1].write_bytes(b"tampered")
                rows = {row["attempt"]: row["state"] for row in script["cycle_status"]()}
                self.assertEqual("invalid-evidence", rows["1.2.3-final-2"])

    def test_hello_world_selects_available_agency_plugin_without_consumer_state(self):
        script = runpy.run_path(str(REPOSITORY / "tools" / "candidate-operational.py"))
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            environment = {**os.environ, "XDG_CONFIG_HOME": str(root / "config"),
                           "XDG_DATA_HOME": str(root / "data"),
                           "XDG_STATE_HOME": str(root / "state")}
            for variant in ("absent", "agency", "broken", "unrelated"):
                with self.subTest(variant=variant):
                    repo = root / variant
                    repo.mkdir()
                    source = root / f"{variant}.py"
                    if variant == "agency":
                        source.write_text(
                            "import copy\nfrom agents_live.agent.providers.copilot import COPILOT\n"
                            "PROVIDER = copy.copy(COPILOT)\nPROVIDER.name = 'agency-copilot'\n")
                    elif variant == "broken":
                        source.write_text("raise RuntimeError('plugin load failed')\n")
                    elif variant == "unrelated":
                        source.write_text("from agents_live.agent.providers.copilot import COPILOT as PROVIDER\n")
                    if variant in {"broken", "unrelated"}:
                        with self.assertRaises(script["OperationalError"]):
                            script["_hello_world_provider"](Path(sys.executable), repo, environment, source)
                    else:
                        selected = script["_hello_world_provider"](
                            Path(sys.executable), repo, environment,
                            None if variant == "absent" else source)
                        self.assertEqual("copilot" if variant == "absent" else "agency-copilot", selected)
                    self.assertFalse((root / "state").exists())
                    self.assertFalse((root / "config").exists())

    def test_release_attempt_evidence_is_immutable_and_scoped(self):
        script = runpy.run_path(str(REPOSITORY / "tools" / "release.py"))
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            scope = script["_write_once"].__globals__
            with mock.patch.dict(scope, {
                "ROOT": root,
                "_git": lambda *_args: str(root / "common"),
                "ACTIVE_ATTEMPT": {"id": "1.2.3-final-1", "target": "1.2.3",
                                   "version": "1.2.3", "source_commit": "a" * 40},
            }):
                first = script["_preparation_path"]("1.2.3")
                payload = {"wheel_sha256": "a" * 64}
                script["_write_once"](first, payload)
                script["_write_once"](first, payload)
                with self.assertRaises(script["ReleaseError"]):
                    script["_write_once"](first, {"wheel_sha256": "b" * 64})
                with self.assertRaises(script["ReleaseError"]):
                    script["_acceptance_path"]("1.2.3rc1")
                scope["ACTIVE_ATTEMPT"] = {
                    **scope["ACTIVE_ATTEMPT"], "id": "1.2.3-final-2"}
                second = script["_preparation_path"]("1.2.3")
                self.assertNotEqual(first, second)
                self.assertFalse(second.exists())
                self.assertEqual(payload, json.loads(first.read_text()))
                self.assertIsNone(script["_receipt_tag_object"]("1.2.3"))

    def test_stable_publication_rejects_noncanonical_and_candidate_tags(self):
        script = runpy.run_path(str(REPOSITORY / "tools" / "release.py"))
        validate = script["_stable_tag_version"]
        self.assertEqual("1.2.3", validate("v1.2.3"))
        for tag in ("v1.2.3rc1", "v1.2.3.dev0+g12345678", "v1.2.3+local",
                    "v01.2.3", "1.2.3", "v1.2.3\n", "main"):
            with self.subTest(tag=tag):
                with self.assertRaises(script["ReleaseError"]):
                    validate(tag)

    def test_publication_requires_stable_metadata_and_finalized_artifact_hashes(self):
        script = runpy.run_path(str(REPOSITORY / "tools" / "release.py"))
        verify = script["verify_publication_assets"]
        scope = verify.__globals__
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            dist = root / "dist"
            dist.mkdir()
            filenames = ("agents_live-1.2.3-py3-none-any.whl", "agents_live-1.2.3.tar.gz",
                         "install.ps1", "install.sh")
            for name in filenames:
                (dist / name).write_bytes(name.encode())
            evidence = {"schema": 1, "version": "1.2.3", "tag": "v1.2.3",
                        "commit": "a" * 40, "tag_object": "b" * 40,
                        "attempt": "1.2.3-final-2", "accepted": True,
                        "artifacts": {name: script["_sha256"](dist / name) for name in filenames}}
            (dist / "release-evidence.json").write_text(json.dumps(evidence))
            metadata = {"tagName": "v1.2.3", "isDraft": False, "isPrerelease": False}
            with mock.patch.dict(scope, {
                "ROOT": root, "_current_version": lambda: "1.2.3",
                "_run": lambda *_args, **_kwargs: json.dumps(metadata),
                "_git": lambda *args: "b" * 40 if args[-1] == "refs/tags/v1.2.3" else "a" * 40,
            }):
                verify("v1.2.3")
                for field in ("isDraft", "isPrerelease"):
                    metadata[field] = True
                    with self.assertRaises(script["ReleaseError"]):
                        verify("v1.2.3")
                    metadata[field] = False
                evidence["attempt"] = "1.2.3rc2"
                (dist / "release-evidence.json").write_text(json.dumps(evidence))
                with self.assertRaises(script["ReleaseError"]):
                    verify("v1.2.3")
                evidence["attempt"] = "1.2.3-final-2"
                (dist / "release-evidence.json").write_text(json.dumps(evidence))
                (dist / filenames[0]).write_bytes(b"replacement")
                with self.assertRaisesRegex(script["ReleaseError"], "differ"):
                    verify("v1.2.3")

    def test_rc_allocation_refuses_consumed_local_and_remote_identities(self):
        script = runpy.run_path(str(REPOSITORY / "tools" / "release.py"))
        prepare = script["prepare_cycle"]
        scope = prepare.__globals__
        for consumed_by in ("history", "remote", "local-deploy", "attempt", "higher"):
            with self.subTest(consumed_by=consumed_by), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                common = root / "common"
                common.mkdir()
                cycle = {"version": "1.2.3", "branch": "main",
                         "next_rc": "1.2.3rc2", "history": {}}
                if consumed_by == "history":
                    cycle["history"]["1.2.3rc2"] = {"status": "rejected"}
                elif consumed_by == "local-deploy":
                    (common / "agents-live-local-deploy" / "candidates" / "1.2.3rc2").mkdir(parents=True)
                elif consumed_by in {"attempt", "higher"}:
                    number = "1.2.3rc3" if consumed_by == "higher" else "1.2.3rc2"
                    (common / "agents-live-release" / "cycle-1.2.3" / number).mkdir(parents=True)
                commands = []

                def git(*args):
                    if args[0] == "status":
                        return ""
                    if args[0] == "branch":
                        return cycle["branch"]
                    if args == ("rev-parse", "--git-common-dir"):
                        return str(common)
                    if args[0] == "rev-parse":
                        return "a" * 40
                    if args[0] == "ls-remote" and consumed_by == "remote":
                        return "a" * 40 + "\trefs/tags/v1.2.3rc2"
                    return ""

                with mock.patch.dict(scope, {
                    "ROOT": root, "_require_tools": lambda: None,
                    "_cycle_configuration": lambda target=None: cycle, "_git": git,
                    "_run": lambda command, **_kwargs: commands.append(command),
                }):
                    with self.assertRaises(script["ReleaseError"]):
                        prepare(rc="1.2.3rc2")
                    self.assertFalse(any(command[:2] == ["git", "worktree"] for command in commands))

    def test_rc_tags_retain_attempts_and_replace_superseded_candidate_branches(self):
        script = runpy.run_path(str(REPOSITORY / "tools" / "release.py"))
        scope = script["_retain_rc_tag"].__globals__
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            origin = base / "origin.git"
            root = base / "checkout"
            subprocess.run(["git", "init", "--bare", "-b", "main", str(origin)], check=True,
                           capture_output=True)
            root.mkdir()

            def git(*arguments, cwd=root):
                return subprocess.run(["git", *arguments], cwd=cwd, check=True,
                                      capture_output=True, text=True).stdout.strip()

            git("init", "-b", "main")
            git("config", "user.name", "Test")
            git("config", "user.email", "test@example.invalid")
            (root / ".github").mkdir()
            (root / ".github" / "release-cycles.toml").write_text(
                'schema = 2\ndefault_cycle = "1.2.3"\n[cycles."1.2.3"]\nbranch = "main"\n')
            git("add", ".")
            git("commit", "-m", "fixture")
            git("remote", "add", "origin", str(origin))
            git("push", "-q", "-u", "origin", "main")
            cycle = root / ".git" / "agents-live-release" / "cycle-1.2.3"
            records = {}
            for identifier in ("1.2.3rc1", "1.2.3rc2", "1.2.3rc3"):
                record = {"schema": 1, "id": identifier, "target": "1.2.3", "kind": "rc",
                          "version": identifier, "branch": f"release/v{identifier}-candidate",
                          "source_commit": git("rev-parse", "HEAD")}
                checkout = cycle / "worktrees" / identifier
                git("worktree", "add", "-q", "-b", record["branch"], str(checkout), "main")
                git("commit", "-q", "--allow-empty", "-m", f"prepare {identifier}", cwd=checkout)
                (cycle / identifier).mkdir(parents=True)
                (cycle / identifier / "attempt.json").write_text(json.dumps(record))
                (cycle / identifier / "commit.json").write_text(json.dumps(
                    {"commit": git("rev-parse", "HEAD", cwd=checkout)}))
                records[identifier] = record
            first = json.loads((cycle / "1.2.3rc1" / "commit.json").read_text())["commit"]
            third = json.loads((cycle / "1.2.3rc3" / "commit.json").read_text())["commit"]
            with mock.patch.dict(scope, {"ROOT": root, "ACTIVE_ATTEMPT": None}):
                script["_retain_rc_tag"](records["1.2.3rc1"], first)
                tag_object = git("rev-parse", "refs/tags/rc/1.2.3rc1")
                script["_retain_rc_tag"](records["1.2.3rc1"], first)
                self.assertEqual("tag", git("cat-file", "-t", tag_object))
                self.assertEqual(first, git("rev-parse", "rc/1.2.3rc1^{commit}"))
                self.assertIn(tag_object, git("ls-remote", "origin", "refs/tags/rc/1.2.3rc1"))
                git("tag", "rc/1.2.3rc2", "main")
                with self.assertRaisesRegex(script["ReleaseError"], "annotated"):
                    script["_retain_rc_tag"](records["1.2.3rc2"], first)
                script["_retain_rc_tag"](records["1.2.3rc3"], third)

                retired = script["_retire_candidate_branches"]("1.2.3rc3")
                self.assertEqual(["release/v1.2.3rc1-candidate"], retired)
                self.assertEqual("", git("branch", "--list", "release/v1.2.3rc1-candidate"))
                self.assertNotEqual("", git("branch", "--list", "release/v1.2.3rc2-candidate"))
                self.assertNotEqual("", git("branch", "--list", "release/v1.2.3rc3-candidate"))
                detached = cycle / "worktrees" / "1.2.3rc1"
                self.assertEqual("", git("branch", "--show-current", cwd=detached))
                self.assertEqual(first, git("rev-parse", "HEAD", cwd=detached))

                with mock.patch.dict(scope, {
                    "ROOT": detached, "ACTIVE_ATTEMPT": records["1.2.3rc1"],
                    "_check_accepted_rc": lambda record: None,
                    "_attempt_path": lambda: cycle / "1.2.3rc1",
                    "_current_version": lambda: "1.2.3rc1",
                    "RELEASE_FILES": (),
                }):
                    script["_check_attempt_checkout"]()
                    scope["ACTIVE_ATTEMPT"] = {**records["1.2.3rc1"], "kind": "final"}
                    with self.assertRaisesRegex(script["ReleaseError"], "exact retained checkout"):
                        script["_check_attempt_checkout"]()

    def test_retention_plan_keeps_recent_releases_and_never_prunes_unretained_commits(self):
        script = runpy.run_path(str(REPOSITORY / "tools" / "release.py"))
        scope = script["retention_plan"].__globals__
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            origin = base / "origin.git"
            root = base / "checkout"
            subprocess.run(["git", "init", "--bare", "-b", "main", str(origin)], check=True,
                           capture_output=True)
            root.mkdir()

            def git(*arguments):
                return subprocess.run(["git", *arguments], cwd=root, check=True,
                                      capture_output=True, text=True).stdout.strip()

            git("init", "-b", "main")
            git("config", "user.name", "Test")
            git("config", "user.email", "test@example.invalid")
            (root / ".github").mkdir()
            (root / ".github" / "release-cycles.toml").write_text(
                'schema = 2\ndefault_cycle = "1.2.3"\n[cycles."1.2.3"]\nbranch = "release/1.2.3"\n')
            git("add", ".")
            git("commit", "-m", "fixture")
            for version in ("1.2.0", "1.2.1", "1.2.2"):
                git("commit", "-q", "--allow-empty", "-m", version)
                git("tag", "-a", f"v{version}", "-m", version)
                git("branch", f"release/{version}")
            git("branch", "release/1.2.3")
            for number in (1, 2):
                git("branch", f"release/v1.2.3rc{number}-candidate")
            git("remote", "add", "origin", str(origin))
            git("push", "-q", "origin", "main", "release/1.2.0")
            git("fetch", "-q", "origin")
            git("switch", "-q", "--orphan", "unretained")
            git("commit", "-q", "--allow-empty", "-m", "unretained")
            git("branch", "release/1.1.9")
            git("switch", "-q", "main")
            with mock.patch.dict(scope, {"ROOT": root, "ACTIVE_ATTEMPT": None}):
                plan = script["retention_plan"]()
            self.assertEqual(["main", "release/1.2.1", "release/1.2.2", "release/1.2.3",
                              "release/v1.2.3rc2-candidate"], plan["keep"])
            pruned = {(item["branch"], item["location"]): item for item in plan["prune"]}
            self.assertEqual({("release/1.2.0", "local"), ("release/1.2.0", "origin"),
                              ("release/v1.2.3rc1-candidate", "local")}, set(pruned))
            self.assertEqual("v1.2.0", pruned[("release/1.2.0", "local")]["retained_by"])
            self.assertEqual("git push origin --delete release/1.2.0",
                             pruned[("release/1.2.0", "origin")]["command"])
            self.assertEqual(["release/1.1.9"], [item["branch"] for item in plan["blocked"]])
            self.assertEqual(7, len(git("branch", "--list", "release/*").splitlines()))

    def test_release_report_retained_final_is_approved(self):
        script = runpy.run_path(str(REPOSITORY / "tools" / "release.py"))
        report = runpy.run_path(str(REPOSITORY / "tools" / "release-report.py"))
        scope = script["cycle_status"].__globals__
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            directory = root / "cycle"
            source = "a" * 40
            cycle = {"version": "1.2.3", "approval": {
                "decision": "approved", "attempt": "1.2.3rc1", "commit": source,
                "decided_on": "2026-09-14",
            }}

            def git(*arguments):
                if arguments[0] == "merge-base":
                    return source
                if arguments[0] == "show":
                    return ('[cycles."1.2.3".approval]\ndecision = "approved"\n'
                            f'commit = "{source}"\ndecided_on = "2026-09-14"\n')
                return ""

            with mock.patch.dict(scope, {
                "ROOT": root, "_cycle_directory": lambda target: directory, "_git": git,
                "_evidence_identity": lambda: {},
            }), mock.patch.object(report["runpy"], "run_path", return_value=script):
                for identifier, kind in (("1.2.3rc1", "rc"), ("1.2.3-final-1", "final")):
                    version = identifier if kind == "rc" else "1.2.3"
                    record = {"schema": 1, "id": identifier, "kind": kind,
                              "target": "1.2.3", "version": version, "source_commit": source,
                              "branch": f"release/v{identifier}-candidate"}
                    artifacts = directory / identifier / "artifacts"
                    artifacts.mkdir(parents=True)
                    preparation = {"schema": script["PREPARATION_SCHEMA"], "prepared": True,
                                   "attempt": identifier, "version": version,
                                   "source_commit": source, "base_commit": source,
                                   "commit": "b" * 40, "tag_object": None, "tag": f"v{version}",
                                   "checkout": str(root), "gates": script["_attempt_gate_commands"](record),
                                   "installers": []}
                    for key, filename in (("wheel", f"agents_live-{version}-py3-none-any.whl"),
                                          ("sdist", f"agents_live-{version}.tar.gz"),
                                          (None, "install.ps1"), (None, "install.sh")):
                        artifact = artifacts / filename
                        artifact.write_bytes(identifier.encode())
                        digest = script["_sha256"](artifact)
                        if key:
                            preparation[key] = str(artifact)
                            preparation[f"{key}_sha256"] = digest
                        else:
                            preparation["installers"].append({"path": str(artifact), "sha256": digest})
                    if kind == "rc":
                        cycle["approval"]["wheel_sha256"] = preparation["wheel_sha256"]
                    else:
                        record.update(accepted_rc="1.2.3rc1", rc_approval_sha256=script["_sha256"](
                            directory / "1.2.3rc1" / "approval.json"))
                    script["_write_once"](directory / identifier / "attempt.json", record)
                    script["_write_once"](directory / identifier / "commit.json", {"commit": "b" * 40})
                    script["_write_once"](directory / identifier / "preparation.json", preparation)
                    if kind == "rc":
                        with mock.patch.dict(scope, {"_cycle_configuration": lambda target=None: cycle}):
                            approval = cycle["approval"]
                            for key, value in (("attempt", "1.2.3rc2"), ("commit", "f" * 40),
                                               ("wheel_sha256", "f" * 64), ("decided_on", None)):
                                invalid = {**approval, key: value}
                                if value is None:
                                    del invalid[key]
                                cycle["approval"] = invalid
                                with self.subTest(approval=key), self.assertRaises(script["ReleaseError"]):
                                    script["_approved_rc"](record)
                            cycle["approval"] = approval
                            script["_write_once"](directory / identifier / "approval.json",
                                                  script["_approved_rc"](record))
                rows = {row["attempt"]: row["state"] for row in report["_local_attempts"](cycle)}
                self.assertEqual({"1.2.3rc1": "prepared", "1.2.3-final-1": "approved"}, rows)

    def test_failed_final_source_check_does_not_seal_approval(self):
        script = runpy.run_path(str(REPOSITORY / "tools" / "release.py"))
        prepare = script["prepare_cycle"]
        scope = prepare.__globals__
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            directory = root / "cycle"
            record = {"id": "1.2.3rc1", "kind": "rc", "target": "1.2.3",
                      "source_commit": "a" * 40}
            approval_path = directory / record["id"] / "approval.json"
            decision = {"decision": "approved", "decided_on": "2026-09-14"}
            changed = "src/agents_live/dispatch.py"
            commands = []

            def git(*args):
                if args[0] == "status":
                    return ""
                if args[0] == "branch":
                    return "main"
                if args[0] == "rev-parse":
                    return "b" * 40
                if args[0] == "merge-base":
                    return "a" * 40
                if args[0] == "diff":
                    return changed
                if args[0] == "show":
                    return ('[cycles."1.2.3".approval]\ndecision = "approved"\n'
                            'commit = "' + "a" * 40 + '"\ndecided_on = "2026-09-14"\n')
                return ""

            write_once = scope["_write_once"]

            def write(path, payload):
                if path == approval_path:
                    self.assertTrue((directory / "allocation.lock").is_dir())
                write_once(path, payload)

            with mock.patch.dict(scope, {
                "ROOT": root, "ACTIVE_ATTEMPT": None, "_require_tools": lambda: None,
                "_cycle_configuration": lambda target=None: {"branch": "main", "version": "1.2.3"},
                "_cycle_directory": lambda target: directory, "_git": git,
                "_load_attempt": lambda identifier: record, "_approved_rc": lambda record: decision,
                "_write_once": write, "_run": lambda command, **kwargs: commands.append(command),
            }):
                with self.assertRaisesRegex(script["ReleaseError"], "accept a new RC"):
                    prepare(from_rc=record["id"])
                self.assertFalse(approval_path.exists())
                self.assertFalse((directory / "allocation.lock").exists())
                decision["decided_on"] = "2026-09-15"
                changed = "docs/release-requirements.md"
                lock = directory / "allocation.lock"
                lock.mkdir(parents=True)
                try:
                    with self.assertRaisesRegex(script["ReleaseError"], "another allocation"):
                        prepare(from_rc=record["id"])
                    self.assertFalse(approval_path.exists())
                finally:
                    lock.rmdir()
                prepare(from_rc=record["id"])
                self.assertEqual(decision, json.loads(approval_path.read_text()))
                self.assertFalse((directory / "allocation.lock").exists())

    def test_release_acceptance_cli_rejects_plugin_repo_and_final_attempt(self):
        script = runpy.run_path(str(REPOSITORY / "tools" / "release.py"))
        main = script["main"]
        scope = main.__globals__
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            operations = mock.Mock(side_effect=AssertionError("acceptance must not execute"))
            record = {"id": "1.2.3-final-1", "target": "1.2.3", "kind": "final"}
            with mock.patch.dict(scope, {
                "ROOT": root, "_cycle_directory": lambda target: root,
                "_load_attempt": lambda identifier: record, "_git": lambda *args: "",
                "_attempt_checkout": lambda record: contextlib.nullcontext(),
                "accept_isolated": operations, "accept_candidate": operations,
            }):
                error = io.StringIO()
                with mock.patch.object(sys, "argv", [
                    "release.py", "--accept-candidate", "--yes", "--agency-plugin", str(root),
                    "--repo", str(root), "--agent", "hello", "--cost-agent", "hello",
                ]), contextlib.redirect_stderr(error), self.assertRaises(SystemExit) as raised:
                    main()
                self.assertEqual(2, raised.exception.code)
                self.assertIn("--agency-plugin applies only to isolated acceptance", error.getvalue())
                error = io.StringIO()
                with mock.patch.object(sys, "argv", [
                    "release.py", "--accept-candidate", "--yes", "--attempt", record["id"],
                ]), contextlib.redirect_stderr(error):
                    self.assertEqual(1, main())
                self.assertIn("final attempts rely on developer RC approval", error.getvalue())
                self.assertFalse((root / "mutation.lock").exists())
                operations.assert_not_called()

    def test_final_gates_audit_exports_without_functional_retesting(self):
        script = runpy.run_path(str(REPOSITORY / "tools" / "release.py"))
        prepare = script["prepare_attempt"]
        scope = prepare.__globals__
        audit = ["uv", "run", "--script", "tools/pre-release-audit.py"]
        build = ["uv", "run", "--script", "tools/release.py", "--build-artifacts"]
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            directory = root / "attempt"
            artifacts = directory / "artifacts"
            directory.mkdir()
            (directory / "commit.json").write_text(json.dumps({"commit": "b" * 40}))
            wheel = artifacts / "agents_live-1.2.3-py3-none-any.whl"
            identity = {"version": "1.2.3", "wheel_sha256": "a" * 64}
            record = {"id": "1.2.3-final-1", "kind": "final", "version": "1.2.3"}
            commands = []
            fail_audit = True
            preserved = mock.Mock(return_value=wheel)
            sealed = mock.Mock()

            def run(command):
                commands.append(command)
                if command == audit:
                    if fail_audit:
                        raise subprocess.CalledProcessError(1, command)
                elif command == build:
                    artifacts.mkdir()
                    wheel.write_bytes(b"retained stable bytes")
                else:
                    self.fail(f"final preparation executed a functional gate: {command}")

            with mock.patch.dict(scope, {
                "ROOT": root, "ACTIVE_ATTEMPT": record, "_attempt_path": lambda: directory,
                "_preparation_path": lambda version: directory / "preparation.json",
                "_check_attempt_checkout": lambda: None, "_candidate_wheel": lambda version: wheel,
                "_artifact_store_dir": lambda version: artifacts, "_run": run,
                "_preserve_release_artifacts": preserved,
                "_release_identity": lambda version, wheel: identity, "_write_preparation": sealed,
            }):
                with self.assertRaises(subprocess.CalledProcessError):
                    prepare()
                self.assertEqual([audit], commands)
                self.assertFalse((directory / "build.json").exists())
                preserved.assert_not_called()
                sealed.assert_not_called()
                fail_audit = False
                commands.clear()
                prepare()
                self.assertEqual([audit, build], commands)
                preserved.assert_called_once()
                self.assertEqual(("1.2.3", wheel), sealed.call_args.args)
                self.assertIsNone(sealed.call_args.kwargs["readiness_recovery"])
                timings = sealed.call_args.kwargs["stage_timings"]
                self.assertEqual("cold", timings["path"])
                self.assertEqual(
                    [("export audit", "source checks", "passed"),
                     ("artifact build", "build", "passed")],
                    [(stage["name"], stage["category"], stage["outcome"])
                     for stage in timings["stages"]])
                sealed.reset_mock()
                commands.clear()
                prepare()
                self.assertEqual([audit], commands)
                self.assertEqual(b"retained stable bytes", wheel.read_bytes())
                preserved.assert_called_once()
                sealed.assert_called_once()
                timings = sealed.call_args.kwargs["stage_timings"]
                self.assertEqual("warm", timings["path"])
                self.assertEqual("reused", timings["stages"][1]["outcome"])
                self.assertIn("retained build record", timings["stages"][1]["reason"])

    def test_final_source_allows_reviewed_local_deploy_tooling_only(self):
        script = runpy.run_path(str(REPOSITORY / "tools" / "release.py"))
        check = script["_check_final_source"]
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)

            def git(*arguments):
                return subprocess.run(["git", *arguments], cwd=root, check=True,
                                      capture_output=True, text=True).stdout.strip()

            git("init", "-b", "main")
            git("config", "user.name", "Test")
            git("config", "user.email", "test@example.invalid")
            (root / "tools").mkdir()
            (root / "tools" / "local-deploy.py").write_text("# original tooling\n")
            manifest = root / ".github" / "release-cycles.toml"
            manifest.parent.mkdir()
            manifest.write_text('[cycles."1.2.3"]\nbranch = "main"\n')
            git("add", ".")
            git("commit", "-m", "approved runtime fixture")
            source = git("rev-parse", "HEAD")
            manifest.write_text(manifest.read_text() + (
                '[cycles."1.2.3".approval]\ndecision = "approved"\n'
                f'commit = "{source}"\ndecided_on = "2026-10-09"\n'))
            (root / "tools" / "local-deploy.py").write_text("# reviewed tooling fix\n")
            git("add", ".")
            git("commit", "-m", "reviewed local deployment tooling")
            with mock.patch.dict(check.__globals__, {
                    "_git": git, "ACTIVE_ATTEMPT": {"target": "1.2.3"}}):
                check(source, git("rev-parse", "HEAD"))
                for path in ("tools/other-tool.py", "src/agents_live/runtime.py"):
                    target = root.joinpath(*path.split("/"))
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_text("# unapproved change\n")
                    git("add", ".")
                    git("commit", "-m", "unapproved change fixture")
                    with self.subTest(path=path), self.assertRaisesRegex(
                            script["ReleaseError"], re.escape(path)):
                        check(source, git("rev-parse", "HEAD"))

    def test_final_source_requires_exact_approval_and_unchanged_runtime(self):
        script = runpy.run_path(str(REPOSITORY / "tools" / "release.py"))
        check = script["_check_final_source"]
        original = '[cycles."1.2.3".approval]\ndecision = "testing"\n'
        promoted = ('[cycles."1.2.3".approval]\n'
                    'decision = "approved"\ncommit = "' + "a" * 40 + '"\ndecided_on = "2026-09-14"\n')
        changed = ".github/release-cycles.toml"

        def git(*args):
            if args[0] == "merge-base":
                return "a" * 40
            if args[0] == "diff":
                return changed
            return original if args[1].startswith("a" * 40) else promoted

        with mock.patch.dict(check.__globals__, {
            "_git": git, "ACTIVE_ATTEMPT": {"target": "1.2.3"}}):
            check("a" * 40, "b" * 40)
            for replacement in (promoted.replace("a" * 40, "c" * 40),
                                promoted.replace("approved", "testing"),
                                promoted.replace("1.2.3", "1.2.4"),
                                promoted.replace("2026-09-14", "not-a-date")):
                with mock.patch.dict(check.__globals__, {"_git": lambda *args: (
                        replacement if args[0] == "show" and args[1].startswith("b" * 40) else git(*args))}):
                    with self.assertRaises(script["ReleaseError"]):
                        check("a" * 40, "b" * 40)
            for path in (".agents/development.md", ".agents/cdl-glp/glp.md", "CLAUDE.md"):
                changed = ".github/release-cycles.toml\n" + path
                with self.subTest(documentation=path):
                    check("a" * 40, "b" * 40)
            for path, category in (("src/agents_live/__init__.py", "runtime"),
                                   ("src/agents_live/dispatch.py", "runtime"),
                                   (".agents/hooks/trigger.py", "collateral"),
                                   (".github/workflows/publish.yml", "collateral")):
                changed = ".github/release-cycles.toml\n" + path
                with self.subTest(path=path), self.assertRaisesRegex(
                        script["ReleaseError"], category + ": " + re.escape(path)):
                    check("a" * 40, "b" * 40)

    def test_legacy_tag_migration_preserves_object_and_refuses_remote_tags(self):
        script = runpy.run_path(str(REPOSITORY / "tools" / "release.py"))
        migrate = script["migrate_legacy_tag"]
        scope = migrate.__globals__
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            remote = ""

            def git(*args):
                if args[0] == "ls-remote":
                    return remote
                return subprocess.run(["git", *args], cwd=root, check=True,
                                      capture_output=True, text=True).stdout.strip()

            git("init", "-b", "main")
            git("config", "user.name", "Test")
            git("config", "user.email", "test@example.invalid")
            (root / "source").write_text("legacy source")
            git("add", ".")
            git("commit", "-m", "legacy candidate")
            git("tag", "-a", "v1.2.3", "-m", "legacy candidate")
            original = git("rev-parse", "v1.2.3")
            receipt = {"commit": git("rev-parse", "HEAD"), "tag_object": original, "installers": []}
            for name in ("wheel", "sdist", "install.ps1", "install.sh"):
                path = root / ".git" / name
                path.write_bytes(name.encode())
                if name in {"wheel", "sdist"}:
                    receipt[name] = str(path)
                    receipt[f"{name}_sha256"] = script["_sha256"](path)
                else:
                    receipt["installers"].append({"path": str(path), "sha256": script["_sha256"](path)})
            store = root / ".git" / "agents-live-release"
            store.mkdir()
            preparation = store / "preparation-1.2.3.json"
            preparation.write_text(json.dumps(receipt))
            before = preparation.read_bytes()
            legacy = {"kind": "legacy-candidate", "status": "rejected", "artifact_version": "1.2.3",
                      **{key: receipt[key] for key in ("commit", "wheel_sha256", "sdist_sha256")}}
            with mock.patch.dict(scope, {
                "ROOT": root, "_git": git,
                "_run": lambda command, **_kwargs: git(*command[1:]),
                "_cycle_configuration": lambda target=None: {"history": {"1.2.3rc1": legacy}},
            }):
                remote = original + "\trefs/tags/v1.2.3"
                with self.assertRaisesRegex(script["ReleaseError"], "remote"):
                    migrate("v1.2.3")
                self.assertEqual(original, git("rev-parse", "v1.2.3"))
                remote = ""
                migrate("v1.2.3")
                migrate("v1.2.3")
                archive = f"refs/tags/archive/legacy-v1.2.3-{original[:12]}"
                self.assertEqual(original, git("rev-parse", archive))
                self.assertEqual("tag", git("cat-file", "-t", archive))
                self.assertEqual("", git("tag", "--list", "v1.2.3"))
                self.assertEqual(before, preparation.read_bytes())


    def test_release_reads_commit_qualified_installed_development_version(self) -> None:
        release = runpy.run_path(str(REPOSITORY / "tools" / "release.py"))
        installed_version = release["_installed_version"]
        scope = installed_version.__globals__
        completed = mock.Mock(
            returncode=0,
            stdout=("agents-live 6.7.0.dev0+g0d2e0159 "
                    "(channel: development, commit: 0d2e0159)\n"),
            stderr="",
        )

        with mock.patch.dict(scope, {
            "_installed_run": lambda _argv: completed,
        }):
            self.assertEqual(
                "6.7.0.dev0+g0d2e0159", installed_version())

    """Assertions that two parts of the tree still agree (#216).

    Each holds a fact that no single module can check, and that a defect
    reached production by breaking.
    """

    def _gate_text(self) -> str:
        return (REPOSITORY / "tools" / "release.py").read_text(encoding="utf-8")

    def test_development_evidence_reuses_only_identical_success(self) -> None:
        script = runpy.run_path(str(REPOSITORY / "tools" / "validate.py"))
        main = script["main"]
        scope = main.__globals__
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "source.py"
            source.write_text("original", encoding="utf-8")
            counter = root / "runs.txt"
            command = [sys.executable, "-c",
                       "from pathlib import Path; "
                       f"path=Path({str(counter)!r}); "
                       "path.write_text(path.read_text()+'run\\n' if path.exists() else 'run\\n')"]
            environment = {"python": "test", "packages": ["one"]}
            def git(*arguments):
                return "source.py\0" if arguments[0] == "ls-files" else "commit"
            with mock.patch.dict(scope, {
                "ROOT": root, "_git": git,
                "_environment": lambda: dict(environment),
                "_commands": lambda *_: [command + ["--repo", str(scope["ROOT"])]],
                "_receipt_directory": lambda: root / "receipts",
            }):
                self.assertEqual(0, main(["focused"]))
                self.assertEqual(0, main(["focused", "--reuse"]))
                other = root / "other-worktree"
                other.mkdir()
                (other / "source.py").write_text("original", encoding="utf-8")
                with mock.patch.dict(scope, {"ROOT": other}):
                    self.assertEqual(0, main(["focused", "--reuse"]))
                self.assertEqual(1, len(counter.read_text().splitlines()))
                source.write_text("changed", encoding="utf-8")
                self.assertEqual(0, main(["focused", "--reuse"]))
                environment["packages"] = ["two"]
                self.assertEqual(0, main(["focused", "--reuse"]))
                self.assertEqual(3, len(counter.read_text().splitlines()))
                command[-1] += "; raise SystemExit(7)"
                self.assertEqual(7, main(["focused", "--reuse"]))
                self.assertEqual(7, main(["focused", "--reuse"]))
                self.assertEqual(5, len(counter.read_text().splitlines()))
                command[-1] = f"from pathlib import Path; Path({str(source)!r}).write_text('raced')"
                self.assertEqual(2, main(["focused"]))
                receipts = [json.loads(path.read_text())
                            for path in (root / "receipts").glob("*.json")]
                self.assertTrue(any(item["exit_code"] == 7 for item in receipts))
                self.assertTrue(any(not item["source_unchanged"] for item in receipts))
                self.assertTrue(all("duration_seconds" in item["results"][0]
                                    for item in receipts))

    def test_development_profiles_keep_artifact_acceptance_separate(self) -> None:
        script = runpy.run_path(str(REPOSITORY / "tools" / "validate.py"))
        commands = script["_commands"]
        with self.assertRaises(ValueError):
            commands("focused", [])
        focused = commands("focused", ["tests.test_smoke"])
        self.assertIn("tests.test_smoke", focused[0])
        source = commands("pr", [])
        self.assertTrue(any("F811" in command for command in source))
        self.assertTrue(any("tests/test_behaviors.py" in command for command in source))
        self.assertFalse(any("--build-artifacts" in command for command in source))
        self.assertEqual([["uv", "run", "--script", "tools/release.py", "--gates"]],
                         commands("release", []))

    def test_release_json_and_markdown_share_routing_decisions(self) -> None:
        script = runpy.run_path(str(REPOSITORY / "tools" / "release-report.py"))
        render = script["_render"]
        config = {"schema": 2, "development_branch": "main", "cycles": {
            "6.9.2": {"branch": "release/6.9.2", "selected_rc": "6.9.2rc5",
                      "next_rc": "6.9.2rc7", "issues": {"deferred": [530]}},
            "6.9.3": {"branch": "main", "next_rc": "6.9.3rc1",
                      "issues": {"planned": [530]}},
        }}
        def github(*arguments):
            if arguments[1] == "repo":
                return {"nameWithOwner": "example/project", "url": "https://github.com/example/project"}
            if arguments[1] == "release":
                return [{"tagName": "v6.9.1", "isDraft": False, "isPrerelease": False}]
            if arguments[1] == "issue":
                return [{"number": number, "title": f"Issue {number}", "state": "OPEN"}
                        for number in (530, 533)]
            return []
        with mock.patch.dict(render.__globals__, {
            "_json": github, "_run": lambda *_: "agents-live 6.9.2rc5 (channel: candidate)",
            "_sha": lambda *_: "d" * 40,
            "_count": lambda *_: (0, 3),
            "_local_attempts": lambda cycle: (
                [{"attempt": "6.9.2rc5", "state": "prepared"}]
                if cycle["version"] == "6.9.2" else []),
        }):
            moment = datetime(2026, 9, 19, tzinfo=timezone.utc)
            markdown = render(config, moment)
            routing = json.loads(render(config, moment, as_json=True))
            self.assertEqual(2, routing["schema"])
            self.assertEqual("main", routing["target_branch"])
            self.assertNotIn("active_bake", routing)
            self.assertEqual({"6.9.2", "6.9.3"}, set(routing["cycles"]))
            self.assertEqual("6.9.2rc5", routing["cycles"]["6.9.2"]["selected_rc"])
            self.assertIn("6.9.3rc1", markdown)
            self.assertIn("Final preparation runs export audit and build checks, not functional retesting.", markdown)
            self.assertIn("Publication audits tagged source and uploads retained bytes without rebuilding.", markdown)
            self.assertIn("#533", markdown)
            self.assertNotIn("bake", markdown.lower())
            self.assertTrue(routing["next_actions"])
            self.assertTrue(all(action in markdown for action in routing["next_actions"]))
            self.assertIn(
                "Resolve remaining planned 6.9.3 work according to the configured "
                "recommendation, then prepare 6.9.3rc1 under release authority.",
                routing["next_actions"][-1],
            )

    def _workflow_text(self, name: str) -> str:
        return (REPOSITORY / ".github" / "workflows" / name).read_text(
            encoding="utf-8")

    def _launch(self, name: str):
        return providers.get(name).prepare(
            ResolvedSpec(
                "invariant", "prompt", "write", (), (), (), name, None, None),
            Request(),
        )

    def _dashboard(self):
        nicegui = mock.MagicMock()
        nicegui.app.get.side_effect = lambda _path: lambda function: function
        nicegui.ui.refreshable.side_effect = lambda function: function
        with mock.patch.dict(sys.modules, {"nicegui": nicegui}):
            from agents_live.cli.scripts import dashboard
        return dashboard

    def _parse(self, name: str, stdout: str):
        return providers.get(name).parse(RawOutput(0, stdout, ""))

    def test_lock_command_excludes_a_contender_and_runs_after_release(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            lock_path = root / "shared.lock"
            result_path = root / "result.txt"
            command = [
                sys.executable,
                "-m",
                "agents_live.cli",
                "lock",
                str(lock_path),
                "--timeout",
                "0",
                "--",
                sys.executable,
                "-c",
                (
                    "from pathlib import Path; "
                    f"Path({str(result_path)!r}).write_text('ran')"
                ),
                "--repo",
                "opaque-child-argument",
            ]
            with hostruntime.exclusive_lock(lock_path, blocking=False):
                refused = subprocess.run(
                    command, check=False, capture_output=True, text=True)
            completed = subprocess.run(
                command, check=False, capture_output=True, text=True)
            result = result_path.read_text(encoding="utf-8")

        self.assertEqual(75, refused.returncode, refused.stderr)
        self.assertIn("lock is busy", refused.stderr)
        self.assertEqual(0, completed.returncode, completed.stderr)
        self.assertEqual("ran", result)

    def test_claude_never_loads_implicit_repository_configuration(self) -> None:
        for mode in ("plan", "write", "pipeline"):
            with self.subTest(mode=mode):
                launch = providers.get("claude").prepare(
                    ResolvedSpec(
                        "isolated", "prompt", mode, (), (), (),
                        "claude", None, None,
                    ),
                    Request(),
                )
                self.assertNotIn("--bare", launch.argv)
                self.assertNotIn("--safe-mode", launch.argv)
                self.assertIn("--disable-slash-commands", launch.argv)
                self.assertEqual("", launch.argv[
                    launch.argv.index("--setting-sources") + 1])
                settings = json.loads(launch.argv[
                    launch.argv.index("--settings") + 1])
                self.assertTrue(settings["disableAllHooks"])
                self.assertFalse(settings["autoMemoryEnabled"])
                self.assertTrue(settings["disableClaudeAiConnectors"])
                environment = dict(launch.env)
                self.assertEqual("1", environment["CLAUDE_CODE_DISABLE_CLAUDE_MDS"])
                self.assertEqual("1", environment["CLAUDE_CODE_DISABLE_AUTO_MEMORY"])
                self.assertEqual("false", environment["CLAUDE_CODE_AUTO_CONNECT_IDE"])
                self.assertEqual("false", environment["ENABLE_CLAUDEAI_MCP_SERVERS"])
                self.assertEqual("0", environment["CLAUDE_CODE_SIMPLE"])
                self.assertEqual("0", environment["CLAUDE_CODE_SAFE_MODE"])
                self.assertEqual(1, launch.argv.count("--strict-mcp-config"))

    def test_claude_classifies_authentication_failure(self) -> None:
        category = providers.get("claude").failure(RawOutput(
            1, '{"is_error":true,"result":"Not logged in / Please run /login"}',
            ""))
        self.assertEqual("authentication_failed", category)

    def test_copilot_explicitly_disables_prompt_mode_repository_code(self) -> None:
        launch = providers.get("copilot").prepare(
            ResolvedSpec(
                "isolated", "prompt", "write", (), (), (
                    ("COPILOT_ALLOW_ALL", "true"),
                    ("GITHUB_COPILOT_PROMPT_MODE_EXTENSIONS", "true"),
                    ("GITHUB_COPILOT_PROMPT_MODE_REPO_HOOKS", "true"),
                    ("GITHUB_COPILOT_PROMPT_MODE_WORKSPACE_MCP", "true"),
                ), "copilot", None, None,
            ),
            Request(),
        )

        environment = dict(launch.env)
        self.assertEqual("false", environment["COPILOT_ALLOW_ALL"])
        self.assertEqual(
            "false", environment["GITHUB_COPILOT_PROMPT_MODE_EXTENSIONS"])
        self.assertEqual(
            "false", environment["GITHUB_COPILOT_PROMPT_MODE_REPO_HOOKS"])
        self.assertEqual(
            "false", environment["GITHUB_COPILOT_PROMPT_MODE_WORKSPACE_MCP"])

    def test_a_provider_that_reports_cost_reports_it_under_one_key(self) -> None:
        """Zero spend and unreported spend look identical on screen.

        The dashboard reads one key. Each provider derives it from a
        different vendor field, so a provider that names its own key
        still parses, still runs, and silently reports nothing. The
        parsers run here against real vendor output rather than being
        read, because a key named only in a docstring reports no spend.
        """
        readers = (REPOSITORY / "src" / "agents_live" / "cli" / "scripts"
                   / "dashboard.py").read_text(encoding="utf-8")
        self.assertIn("list_cost_usd", readers)
        self.assertEqual(
            set(providers.names()), set(PROVIDER_SPEND),
            "a new provider must declare whether it reports spend, or it "
            "joins the suite reporting none and nobody notices")
        for name, stdout in PROVIDER_SPEND.items():
            if stdout is None:
                continue  # a provider that reports no spend owes no key
            with self.subTest(provider=name):
                usage = dict(self._parse(name, stdout).usage)
                self.assertIn(
                    "list_cost_usd", usage,
                    f"{name} reports cost under a key the dashboard "
                    "does not read, so its spend shows as nothing")
                self.assertTrue(
                    Decimal(usage["list_cost_usd"]) > 0,
                    f"{name} parsed vendor output that reported spend and "
                    "produced a figure the dashboard cannot distinguish "
                    "from a free run")

    def test_no_provider_captures_its_output_through_a_posix_only_terminal(
            self) -> None:
        """A PTY is `script -qec`, so Windows ignores the request.

        Cost was captured from a footer the CLI printed only to a
        terminal. Windows allocates none, ignores the flag without
        error, and recorded no spend at all for months.
        """
        for name in providers.names():
            with self.subTest(provider=name):
                self.assertFalse(
                    self._launch(name).use_pty,
                    f"{name} depends on a terminal that exists on POSIX "
                    "and is silently absent on Windows")

    def test_a_provider_that_reports_cost_asks_for_machine_readable_output(
            self) -> None:
        """Scraping a human footer is what made cost platform-specific.

        A structured stream carries the same figures on every host, so
        the request for one is the property worth holding.
        """
        for name, stdout in PROVIDER_SPEND.items():
            if stdout is None:
                continue
            with self.subTest(provider=name):
                self.assertIn(
                    "--output-format", self._launch(name).argv,
                    f"{name} would parse a human-facing footer, which is "
                    "printed on some hosts and not others")

    def test_every_flag_a_provider_emits_is_one_its_cli_accepts(self) -> None:
        """A fake runner accepts any flag; the real CLI does not.

        The provider seam was covered by tests that recorded argv and
        asserted what the code already emitted, so ``--mcp`` -- a flag
        neither ``copilot`` nor ``claude`` has ever had -- was asserted
        into place and every agent declaring ``mcps`` failed at startup
        against the real binary (#296). Ask the installed CLI what it
        accepts instead of asking the code what it sends.
        """
        checked = 0
        for name in providers.names():
            argv = self._launch_with_project_mcp(name).argv
            if argv[0] == sys.executable:
                continue  # an in-tree double, whose flags this repo defines
            executable = shutil.which(argv[0])
            if executable is None:
                continue  # the CLI this provider drives is not installed here
            help_text = "\n".join(
                subprocess.run(
                    [executable, *help_argv], capture_output=True, text=True,
                    check=False, timeout=120).stdout
                for help_argv in providers.get(name).cli.help_argvs
            )
            if "--help" not in help_text:
                continue  # the probe itself did not answer; prove nothing
            checked += 1
            for flag in (token for token in argv if token.startswith("--")):
                with self.subTest(provider=name, flag=flag):
                    self.assertRegex(
                        help_text, re.escape(flag) + r"(?![\w-])",
                        f"{name} sends {flag}, which {argv[0]} does not "
                        "accept, so every run of an agent that reaches "
                        "this path fails before the agent starts")
        if not checked:
            self.skipTest("no provider CLI is installed on this host")

    def _launch_with_project_mcp(self, name: str):
        """A launch that exercises the project-MCP path, which is where a
        declared ``mcps`` list turns into flags."""
        return providers.get(name).prepare(
            ResolvedSpec(
                "invariant", "prompt", "write", (),
                (McpServer("repo-tool", {"type": "stdio", "command": "uv"}),),
                (("AGENTS_LIVE_PROJECT_MCP_CONFIG", "config.json"),),
                name, None, None),
            Request(),
        )

    def test_every_test_file_is_run_by_the_gates_and_by_ci(self) -> None:
        """A suite the release does not run is not a gate.

        The gates and the workflow both name test files one at a time, so
        adding a file is silently adding an unrun file unless both lists
        move with it.
        """
        gates = self._gate_text()
        workflow = self._workflow_text("test.yml")
        files = sorted(path.name for path in
                       (REPOSITORY / "tests").glob("test_*.py"))
        self.assertTrue(files)
        for name in files:
            with self.subTest(name=name):
                self.assertIn(f"tests/{name}", gates)
                self.assertIn(f"tests/{name}", workflow)

    def test_publish_uses_release_attached_accepted_artifacts(self) -> None:
        publish = self._workflow_text("publish.yml")
        self.assertIn(
            "github.event_name == 'workflow_dispatch' || "
            "!github.event.release.prerelease",
            publish,
        )
        self.assertIn("gh release download", publish)
        self.assertIn("--pattern '*.whl'", publish)
        self.assertIn("--pattern '*.tar.gz'", publish)
        self.assertIn("sha256sum --check", publish)
        self.assertNotIn("verified-release-dist", publish)
        self.assertNotIn("actions/download-artifact@v4", publish)
        self.assertNotIn("gh release upload", publish)
        self.assertNotIn("tools/release.py --gates", publish)
        self.assertNotIn("tests/test_", publish)
        self.assertNotIn("workflows/test.yml", publish)
        self.assertNotIn("--accept-candidate", publish)

    def test_publish_audits_tagged_source_before_resolving_identity(self) -> None:
        import yaml

        jobs = yaml.safe_load(self._workflow_text("publish.yml"))["jobs"]
        resolve = jobs["resolve"]
        steps = resolve["steps"]
        checkout = next(index for index, step in enumerate(steps)
                        if step.get("uses") == "actions/checkout@v7")
        setup = next(index for index, step in enumerate(steps)
                     if step.get("uses", "").startswith("astral-sh/setup-uv@"))
        audits = [(index, step) for index, step in enumerate(steps)
                  if "tools/pre-release-audit.py" in step.get("run", "")]
        self.assertEqual(1, len(audits))
        audit, step = audits[0]
        self.assertEqual("uv run --script tools/pre-release-audit.py", step["run"])
        self.assertNotIn("if", step)
        self.assertFalse(step.get("continue-on-error", False))
        verify = next(index for index, step in enumerate(steps)
                      if "--verify-publication " in step.get("run", ""))
        target = next(index for index, step in enumerate(steps) if step.get("id") == "target")
        self.assertLess(checkout, setup)
        self.assertLess(setup, audit)
        self.assertLess(audit, verify)
        self.assertLess(verify, target)
        self.assertEqual(
            "${{ github.event_name == 'workflow_dispatch' && inputs.tag || github.ref }}",
            steps[checkout]["with"]["ref"])
        self.assertEqual("resolve", jobs["publish"]["needs"])

    def test_pre_release_audit_allows_rfc_2606_fixture_email(self) -> None:
        audit = runpy.run_path(
            str(REPOSITORY / "tools" / "pre-release-audit.py"))
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            fixture = root / "fixture.txt"
            fixture.write_text("fixture@example.invalid\n", encoding="utf-8")
            self.assertEqual([], audit["scan_file"](fixture, root))

    def test_ci_avoids_duplicate_main_runs_and_keeps_merge_queue_checks(
            self) -> None:
        workflow = self._workflow_text("test.yml")
        self.assertNotRegex(workflow, r"(?m)^  push:")
        self.assertRegex(workflow, r"(?m)^  merge_group:")
        self.assertIn("Documentation-only change", workflow)
        self.assertIn("src/agents_live/skill/SKILL.md", workflow)
        self.assertIn("src/agents_live/skill/templates/*", workflow)

    def test_ci_parallelizes_source_and_exact_wheel_readiness(self) -> None:
        import yaml

        workflow = self._workflow_text("test.yml")
        jobs = yaml.safe_load(workflow)["jobs"]
        self.assertEqual(
            "${{ steps.upload.outputs.artifact-id }}",
            jobs["wheel"]["outputs"]["artifact-id"])
        upload = next(step for step in jobs["wheel"]["steps"]
                      if step.get("id") == "upload")
        self.assertEqual("actions/upload-artifact@v4", upload["uses"])
        for job in ("readiness", "bootstrap-readiness"):
            download = next(step["with"] for step in jobs[job]["steps"]
                            if step.get("uses") == "actions/download-artifact@v4")
            self.assertEqual("${{ needs.wheel.outputs.artifact-id }}",
                             download["artifact-ids"])
            self.assertTrue(download["merge-multiple"])
            self.assertNotIn("name", download)
        self.assertRegex(workflow, r"(?m)^  source:")
        self.assertRegex(workflow, r"(?m)^  wheel:")
        self.assertRegex(workflow, r"(?m)^  readiness:")
        self.assertRegex(workflow, r"(?m)^  bootstrap-readiness:")
        self.assertRegex(workflow, r"(?m)^  test:")
        self.assertIn("suite:", workflow)
        self.assertIn("exact-wheel-${{ github.run_id }}", workflow)
        self.assertIn("needs.wheel.outputs.sha256", workflow)
        self.assertIn("sha256sum --check", workflow)
        self.assertIn("--wheel dist/${{ needs.wheel.outputs.name }}", workflow)
        self.assertIn("tools/release.py --build-artifacts", workflow)
        self.assertIn("tools/bootstrap-readiness.py", workflow)
        self.assertIn("bootstrap-readiness]", workflow)

    def test_workflow_actions_use_node24_and_real_cache_inputs(self) -> None:
        test = self._workflow_text("test.yml")
        publish = self._workflow_text("publish.yml")
        for workflow in (test, publish):
            with self.subTest(workflow=workflow.splitlines()[0]):
                self.assertIn("actions/checkout@v7", workflow)
                self.assertIn("astral-sh/setup-uv@v10.0.1", workflow)
                self.assertIn("cache-dependency-glob: pyproject.toml", workflow)
                self.assertNotIn("actions/checkout@v4", workflow)
                self.assertNotIn("astral-sh/setup-uv@v5", workflow)
        self.assertIn("fetch-depth: 0", test)
        self.assertIn("ref: ${{ inputs.ref || github.sha }}", test)
        self.assertIn("ref: ${{ inputs.ref || github.ref }}", test)
        self.assertIn("ref: ${{ needs.resolve.outputs.sha }}", publish)

    def test_the_release_gates_pin_the_smoketest_to_this_checkout(self) -> None:
        """Without ``--repo`` the smoketest acts on whatever root
        resolves, which on a configured host is another project."""
        gates = self._gate_text()
        self.assertRegex(
            gates, r'"--repo",\s*str\(ROOT\),\s*"smoketest"')

    def test_release_artifacts_build_from_tracked_source_only(self) -> None:
        release = runpy.run_path(str(REPOSITORY / "tools" / "release.py"))
        build = release["_build_release_artifacts"]
        scope = build.__globals__
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            subprocess.run(
                ["git", "init", "--quiet"], cwd=root, check=True)
            release_files = tuple(root / name for name in (
                "pyproject.toml", "src/__init__.py", "src/VERSION",
                "src/changelog.md"))
            bootstrap_inputs = tuple(root / name for name in (
                "install.ps1", "install.sh"))
            for path in release_files:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("committed\n", encoding="utf-8")
            bootstrap_inputs[0].write_text(
                "$embeddedVersion = ''\n", encoding="utf-8")
            bootstrap_inputs[1].write_text(
                'embedded_version=""\n', encoding="utf-8")
            (root / "tracked.txt").write_text("tracked\n", encoding="utf-8")
            subprocess.run(
                ["git", "add", "."], cwd=root, check=True)
            subprocess.run([
                "git", "-c", "user.name=Test", "-c",
                "user.email=test@example.invalid", "commit", "--quiet",
                "-m", "initial",
            ], cwd=root, check=True)
            release_files[-1].write_text("release\n", encoding="utf-8")
            excluded = root / ".copilot-tracking" / "pr" / "pr.md"
            excluded.parent.mkdir(parents=True)
            excluded.write_text("local only\n", encoding="utf-8")
            (root / ".git" / "info" / "exclude").write_text(
                ".copilot-tracking/\n", encoding="utf-8")
            (root / "dist").mkdir()
            observed: dict[str, bool] = {}

            def run(command: list[str], *, capture: bool = False) -> str:
                if command[:2] == ["git", "archive"]:
                    subprocess.run(command, cwd=root, check=True)
                elif command[:2] == ["uv", "build"]:
                    source = Path(command[-1])
                    observed["tracked"] = (source / "tracked.txt").is_file()
                    observed["excluded"] = (
                        source / ".copilot-tracking" / "pr" / "pr.md").exists()
                    observed["overlay"] = (
                        source / "src" / "changelog.md").read_text(
                            encoding="utf-8") == "release\n"
                else:
                    raise AssertionError(command)
                return ""

            with mock.patch.dict(scope, {
                "ROOT": root,
                "RELEASE_FILES": release_files,
                "BOOTSTRAP_BUILD_INPUTS": bootstrap_inputs,
                "_current_version": lambda: "1.2.3",
                "_run": run,
            }):
                build()

            self.assertEqual({
                "tracked": True,
                "excluded": False,
                "overlay": True,
            }, observed)
            self.assertIn(
                "$embeddedVersion = '1.2.3'",
                (root / "dist" / "install.ps1").read_text(encoding="utf-8"))
            self.assertIn(
                'embedded_version="1.2.3"',
                (root / "dist" / "install.sh").read_text(encoding="utf-8"))

    def test_release_prepare_revalidates_files_after_gates(self) -> None:
        """A gate-time editor save must not produce a partial release (#227)."""
        release = runpy.run_path(str(REPOSITORY / "tools" / "release.py"))
        prepare = release["prepare"]
        scope = prepare.__globals__
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            subprocess.run(
                ["git", "init", "--quiet"], cwd=root, check=True,
                capture_output=True, text=True)
            files = tuple(root / name for name in (
                "pyproject.toml", "__init__.py", "VERSION", "changelog.md"))
            original = {}
            for index, path in enumerate(files):
                content = f"original {index}\n".encode()
                path.write_bytes(content)
                original[path] = content
            commands: list[list[str]] = []
            current_branch = "main"

            def update_versions(_current: str, _target: str) -> None:
                for path in files:
                    path.write_text("release\n", encoding="utf-8")

            def git(*args: str) -> str:
                if args == ("rev-parse", "HEAD"):
                    return "original-head"
                if args == ("branch", "--show-current"):
                    return current_branch
                if args == ("diff", "--name-only"):
                    return "\n".join(
                        path.name for path in files
                        if path.read_bytes() != original[path])
                if args in (
                    ("diff", "--cached", "--name-only"),
                    ("ls-files", "--others", "--exclude-standard"),
                ):
                    return ""
                raise AssertionError(args)

            def run(command: list[str], *, capture: bool = False) -> str:
                nonlocal current_branch
                commands.append(command)
                if command[:3] == ["git", "switch", "-c"]:
                    current_branch = command[3]
                if command == ["gate"]:
                    files[-1].write_bytes(original[files[-1]])
                return ""

            scope.update({
                "ROOT": root,
                "RELEASE_FILES": files,
                "_require_tools": lambda: None,
                "_current_version": lambda: "1.0.0",
                "_next_version": lambda _current, _bump: "1.1.0",
                "_check_bump": lambda _bump: "minor",
                "_print_plan": lambda *_args: None,
                "_check_prepare_state": lambda *_args, **_kwargs: None,
                "_acceptance_path": lambda _version: root / "acceptance.json",
                "_preparation_path": lambda _version: root / "preparation.json",
                "_checkpoint_path": lambda _version: root / "checkpoint.json",
                "_artifact_store_dir": lambda _version: root / "artifacts",
                "_candidate_branch": lambda _version: "release/v1.1.0-candidate",
                "_update_versions": update_versions,
                "_gate_commands": lambda: [["gate"]],
                "_git": git,
                "_run": run,
                "subprocess": mock.Mock(run=mock.Mock()),
            })

            with self.assertRaisesRegex(
                    release["ReleaseError"],
                    "version bump changed an unexpected file set"):
                prepare("minor")

            self.assertEqual(original, {
                path: path.read_bytes() for path in files})
            self.assertNotIn(["git", "add"], [command[:2] for command in commands])
            self.assertNotIn(
                ["git", "commit"], [command[:2] for command in commands])
            self.assertIn(
                ["git", "switch", "-c", "release/v1.1.0-candidate"],
                commands)

    def test_release_diff_rejects_staged_and_untracked_files(self) -> None:
        release = runpy.run_path(str(REPOSITORY / "tools" / "release.py"))
        check_release_diff = release["_check_release_diff"]
        scope = check_release_diff.__globals__
        expected = "\n".join(
            path.relative_to(REPOSITORY).as_posix()
            for path in release["RELEASE_FILES"])

        for staged, untracked in (
            ("unexpected.txt", ""),
            ("", "unexpected.txt"),
        ):
            with self.subTest(staged=bool(staged), untracked=bool(untracked)):
                def git(*args: str) -> str:
                    return {
                        ("diff", "--name-only"): expected,
                        ("diff", "--cached", "--name-only"): staged,
                        ("ls-files", "--others", "--exclude-standard"): untracked,
                    }[args]

                scope["_git"] = git
                with self.assertRaisesRegex(
                        release["ReleaseError"],
                        "version bump changed an unexpected file set"):
                    check_release_diff()

    def test_release_index_rejects_an_editor_save_after_git_add(self) -> None:
        release = runpy.run_path(str(REPOSITORY / "tools" / "release.py"))
        check_release_index = release["_check_release_index"]
        scope = check_release_index.__globals__
        expected = "\n".join(
            path.relative_to(REPOSITORY).as_posix()
            for path in release["RELEASE_FILES"])

        def git(*args: str) -> str:
            return {
                ("diff", "--name-only"): "src/agents_live/__init__.py",
                ("diff", "--cached", "--name-only"): expected,
                ("ls-files", "--others", "--exclude-standard"): "",
            }[args]

        scope["_git"] = git
        with self.assertRaisesRegex(
                release["ReleaseError"], "staged release changed before commit"):
            check_release_index()

    def test_release_commit_rejects_post_validation_changes(self) -> None:
        release = runpy.run_path(str(REPOSITORY / "tools" / "release.py"))
        check_release_commit = release["_check_release_commit"]
        scope = check_release_commit.__globals__
        files = release["RELEASE_FILES"]
        validated = {path: b"validated\n" for path in files}
        expected = [
            path.relative_to(REPOSITORY).as_posix() for path in files]
        expected_blobs = {
            path: release["_blob_id"](path, content)
            for path, content in validated.items()
        }

        for extra, changed_file in (
            ("unexpected.txt", None),
            (None, files[0]),
        ):
            with self.subTest(extra=extra, changed_file=changed_file):
                changed = [*expected, *([extra] if extra else [])]

                def git(*args: str) -> str:
                    if args == ("diff", "--name-only", "HEAD^..HEAD"):
                        return "\n".join(changed)
                    _, reference = args
                    relative = reference.removeprefix("HEAD:")
                    path = next(
                        item for item in files
                        if item.relative_to(REPOSITORY).as_posix() == relative)
                    return (
                        "different-blob"
                        if path == changed_file else expected_blobs[path]
                    )

                scope["_git"] = git
                message = (
                    "unexpected file set" if extra else
                    "changed after validation"
                )
                with self.assertRaisesRegex(release["ReleaseError"], message):
                    check_release_commit(validated)

    def test_unpublished_release_requires_the_candidate_branch(self) -> None:
        release = runpy.run_path(str(REPOSITORY / "tools" / "release.py"))
        check = release["_check_publish_state"]
        scope = check.__globals__
        expected_files = "\n".join(
            path.relative_to(REPOSITORY).as_posix()
            for path in release["RELEASE_FILES"])
        branch = "release/v1.2.3-candidate"

        def git(*args: str) -> str:
            return {
                ("status", "--porcelain"): "",
                ("branch", "--show-current"): branch,
                ("rev-parse", "HEAD"): "candidate",
                ("rev-parse", "origin/main"): "base",
                ("rev-list", "--count", "origin/main..HEAD"): "1",
                ("merge-base", "HEAD", "origin/main"): "base",
                ("cat-file", "-t", "v1.2.3"): "tag",
                ("rev-parse", "v1.2.3^{}"): "candidate",
                ("diff", "--name-only", "HEAD^..HEAD"): expected_files,
            }[args]

        with mock.patch.dict(scope, {
            "_git": git,
            "_run": mock.Mock(),
        }):
            self.assertTrue(check("1.2.3"))
            branch = "main"
            with self.assertRaisesRegex(
                    release["ReleaseError"], "must remain on"):
                check("1.2.3")

    def test_publish_rejects_missing_candidate_acceptance_before_gates(self) -> None:
        release = runpy.run_path(str(REPOSITORY / "tools" / "release.py"))
        publish = release["publish"]
        scope = publish.__globals__
        gate_commands = mock.Mock(return_value=[])
        with mock.patch.dict(scope, {
            "_require_tools": lambda: None,
            "_current_version": lambda: "1.2.3",
            "_check_publish_state": lambda _version: True,
            "_check_preparation": lambda _version: {"prepared": True},
            "_check_candidate_acceptance": mock.Mock(
                side_effect=release["ReleaseError"]("accept candidate first")),
            "_gate_commands": gate_commands,
        }), mock.patch.object(
            scope["subprocess"], "run", return_value=mock.Mock(returncode=1)
        ):
            with self.assertRaisesRegex(
                    release["ReleaseError"], "accept candidate first"):
                publish()
        gate_commands.assert_not_called()

    def test_publish_uses_receipts_without_rerunning_gates(self) -> None:
        release = runpy.run_path(str(REPOSITORY / "tools" / "release.py"))
        publish = release["publish"]
        scope = publish.__globals__
        publish_states = mock.Mock(return_value=True)
        preparation = mock.Mock(return_value={
            "prepared": True,
            "commit": "candidate-commit",
            "tag_object": "annotated-tag-object",
            "wheel": "dist/agents_live-1.2.3-py3-none-any.whl",
            "sdist": "dist/agents_live-1.2.3.tar.gz",
            "installers": [
                {"path": f"dist/{name}", "sha256": "digest"}
                for name in release["BOOTSTRAP_ASSETS"]
            ],
        })
        acceptance = mock.Mock(return_value={"accepted": True})
        release_notes = mock.Mock()
        commands: list[list[str]] = []
        with mock.patch.dict(scope, {
            "_require_tools": lambda: None,
            "_current_version": lambda: "1.2.3",
            "_check_publish_state": publish_states,
            "_check_preparation": preparation,
            "_check_candidate_acceptance": acceptance,
            "_release_notes": lambda _version: "notes",
            "_write_artifact_manifest": lambda *_args: Path("SHA256SUMS-1.2.3"),
            "_run": lambda command, **_kwargs: commands.append(command) or "",
            "_write_release_notes": release_notes,
        }), mock.patch.object(
            scope["subprocess"], "run", return_value=mock.Mock(returncode=1)
        ):
            publish()
        publish_states.assert_called_once_with("1.2.3")
        preparation.assert_called_once_with("1.2.3")
        acceptance.assert_called_once_with("1.2.3")
        self.assertEqual(
            [[
                "git", "push", "--atomic", "origin",
                "candidate-commit:refs/heads/main",
                "annotated-tag-object:refs/tags/v1.2.3",
            ]],
            commands,
        )
        release_notes.assert_called_once_with(
            "v1.2.3", "notes", create=True,
            assets=(
                Path("SHA256SUMS-1.2.3"),
                Path("dist/agents_live-1.2.3-py3-none-any.whl"),
                Path("dist/agents_live-1.2.3.tar.gz"),
                                *(Path(f"dist/{name}")
                                    for name in release["BOOTSTRAP_ASSETS"]),
            ),
            resume_draft=False)

    def test_release_artifacts_are_uploaded_before_draft_publication(self) -> None:
        release = runpy.run_path(str(REPOSITORY / "tools" / "release.py"))
        write_notes = release["_write_release_notes"]
        scope = write_notes.__globals__
        commands: list[list[str]] = []
        with mock.patch.dict(scope, {
            "_run": lambda command, **_kwargs: commands.append(command) or "",
        }):
            write_notes(
                "v1.2.3", "notes", create=True,
                assets=(
                    Path("SHA256SUMS-1.2.3"),
                    Path("dist/agents_live-1.2.3-py3-none-any.whl"),
                    Path("dist/agents_live-1.2.3.tar.gz"),
                ))
        self.assertEqual("create", commands[0][2])
        self.assertIn("--draft", commands[0])
        self.assertNotIn("SHA256SUMS-1.2.3", commands[0])
        self.assertEqual([
            "gh", "release", "upload", "v1.2.3",
            "SHA256SUMS-1.2.3",
            str(Path("dist/agents_live-1.2.3-py3-none-any.whl")),
            str(Path("dist/agents_live-1.2.3.tar.gz")), "--clobber",
        ], commands[1])
        self.assertEqual([
            "gh", "release", "edit", "v1.2.3", "--draft=false",
        ], commands[2])

    def test_preparation_receipt_binds_gates_commit_and_artifacts(self) -> None:
        release = runpy.run_path(str(REPOSITORY / "tools" / "release.py"))
        write = release["_write_preparation"]
        check = release["_check_preparation"]
        scope = write.__globals__
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            wheel = root / "dist" / "agents_live-1.2.3-py3-none-any.whl"
            sdist = root / "dist" / "agents_live-1.2.3.tar.gz"
            wheel.parent.mkdir()
            wheel.write_bytes(b"candidate wheel")
            sdist.write_bytes(b"candidate sdist")
            for name in release["BOOTSTRAP_ASSETS"]:
                (wheel.parent / name).write_bytes(name.encode())
            receipt = root / "preparation.json"

            def git(*args: str) -> str:
                return {
                    ("rev-parse", "refs/tags/v1.2.3"): "tag-object",
                    ("rev-parse", "HEAD"): "candidate-commit",
                    ("rev-parse", "HEAD^"): "base-commit",
                }[args]

            with mock.patch.dict(scope, {
                "ROOT": root,
                "_preparation_path": lambda _version: receipt,
                "_candidate_wheel": lambda _version: wheel,
                "_gate_commands": lambda: [["gate", "--exact"]],
                "_evidence_identity": lambda: {
                    "platform": "test-platform",
                    "python_version": "3.12.0",
                    "workflow_sha256": "workflow-digest",
                },
                "_git": git,
            }):
                write("1.2.3", wheel)
                payload = check("1.2.3")
                self.assertEqual("candidate-commit", payload["commit"])
                self.assertEqual([["gate", "--exact"]], payload["gates"])
                for field in (
                    "platform", "python_version", "workflow_sha256"):
                    with self.subTest(field=field):
                        stale = dict(payload)
                        stale[field] = "stale"
                        receipt.write_text(json.dumps(stale), encoding="utf-8")
                        with self.assertRaisesRegex(
                                release["ReleaseError"], f"stale.*{field}"):
                            check("1.2.3")
                payload["wheel_sha256"] = "stale"
                receipt.write_text(json.dumps(payload), encoding="utf-8")
                with self.assertRaisesRegex(
                        release["ReleaseError"], "stale.*wheel_sha256"):
                    check("1.2.3")

    def test_readiness_recovery_binds_committed_validator_and_commands(self) -> None:
        release = runpy.run_path(str(REPOSITORY / "tools" / "release.py"))
        gates = release["_preparation_gates"]
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            subprocess.run(["git", "init", "-q", str(root)], check=True)
            validator = root / "tools" / "dashboard-readiness.py"
            validator.parent.mkdir()
            validator.write_bytes(b"print('fixture readiness')\n")
            subprocess.run(["git", "-C", str(root), "add", "."], check=True)
            subprocess.run([
                "git", "-C", str(root), "-c", "user.name=Test",
                "-c", "user.email=test@example.invalid", "commit", "-qm", "validator",
            ], check=True)
            commit = subprocess.check_output(
                ["git", "-C", str(root), "rev-parse", "HEAD"], text=True).strip()
            digest = release["_sha256"](validator)
            attempt = root / "attempt"
            harness = attempt / "validators" / digest / validator.name
            harness.parent.mkdir(parents=True)
            harness.write_bytes(validator.read_bytes())
            wheel = attempt / "artifacts" / "fixture.whl"
            recovery = {"tool_commit": commit, "sha256": digest, "path": str(harness)}
            preparation = {"checkout": str(root), "wheel": str(wheel),
                           "readiness_recovery": recovery}
            with mock.patch.dict(gates.__globals__, {"ROOT": root}):
                expected = release["_gate_commands"]()
                expected[-1] = ["uv", "run", "--script", str(harness), "--wheel", str(wheel)]
                self.assertEqual(expected, gates(preparation, {"kind": "rc"}))
                harness.write_bytes(b"changed")
                with self.assertRaisesRegex(release["ReleaseError"], "validator changed"):
                    gates(preparation, {"kind": "rc"})
                replacement = release["_sha256"](harness)
                alternate = attempt / "validators" / replacement / validator.name
                alternate.parent.mkdir()
                alternate.write_bytes(harness.read_bytes())
                recovery.update(sha256=replacement, path=str(alternate))
                with self.assertRaisesRegex(release["ReleaseError"], "committed source"):
                    gates(preparation, {"kind": "rc"})

    def test_readiness_recovery_requires_build_and_restores_checkout(self) -> None:
        release = runpy.run_path(str(REPOSITORY / "tools" / "release.py"))
        recover = release["requalify_attempt"]
        scope = recover.__globals__
        with tempfile.TemporaryDirectory() as temporary:
            cycle = Path(temporary)
            record = {"id": "1.2.3rc1", "target": "1.2.3"}
            directory = cycle / record["id"]
            directory.mkdir()
            checkout = cycle / "worktrees" / record["id"]
            checkout.mkdir(parents=True)
            original_root = scope["ROOT"]
            original_files = scope["RELEASE_FILES"]
            executions = []

            def prepare(**kwargs):
                executions.append(kwargs)
                self.assertEqual(checkout, scope["ROOT"])
                self.assertTrue(all(path.is_relative_to(checkout) for path in scope["RELEASE_FILES"]))
                raise release["ReleaseError"]("fixture failed gate")

            with mock.patch.dict(scope, {
                "ACTIVE_ATTEMPT": record,
                "_git": lambda *args: "" if args[0] == "status" else "a" * 40,
                "_cycle_directory": lambda _target: cycle,
                "_attempt_path": lambda: directory,
                "prepare_attempt": prepare,
            }), mock.patch.object(subprocess, "check_output", return_value=b"fixture"):
                with self.assertRaisesRegex(release["ReleaseError"], "immutable build"):
                    recover()
                self.assertEqual([], executions)
                (directory / "build.json").write_text("{}", encoding="utf-8")
                with self.assertRaisesRegex(release["ReleaseError"], "failed gate"):
                    recover()
                self.assertEqual(original_root, scope["ROOT"])
                self.assertEqual(original_files, scope["RELEASE_FILES"])
                self.assertEqual(1, len(executions))
                self.assertFalse((directory / "preparation.json").exists())

    def test_release_receipts_consume_real_worktree_artifacts(self) -> None:
        release = runpy.run_path(str(REPOSITORY / "tools" / "release.py"))
        scope = release["_write_preparation"].__globals__
        version = "1.2.3"
        with tempfile.TemporaryDirectory() as temporary:
            primary = Path(temporary) / "primary"
            sibling = Path(temporary) / "linked checkout"
            subprocess.run(["git", "init", "-q", str(primary)], check=True)
            for message in ("base", "candidate"):
                subprocess.run([
                    "git", "-C", str(primary), "-c", "user.name=Test",
                    "-c", "user.email=test@example.invalid", "commit",
                    "--allow-empty", "-qm", message,
                ], check=True)
            subprocess.run([
                "git", "-C", str(primary), "-c", "user.name=Test",
                "-c", "user.email=test@example.invalid", "tag",
                "-a", f"v{version}", "-m", "candidate",
            ], check=True)
            subprocess.run([
                "git", "-C", str(primary), "worktree", "add", "--detach",
                str(sibling),
            ], capture_output=True, check=True)
            for checkout in (primary, sibling):
                with self.subTest(linked=checkout == sibling), mock.patch.dict(
                    scope, {"ROOT": checkout},
                ):
                    workflow = checkout / ".github" / "workflows" / "test.yml"
                    workflow.parent.mkdir(parents=True)
                    workflow.write_text("fixture workflow", encoding="utf-8")
                    dist = checkout / "dist"
                    dist.mkdir()
                    names = (
                        f"agents_live-{version}-py3-none-any.whl",
                        f"agents_live-{version}.tar.gz",
                        *release["BOOTSTRAP_ASSETS"],
                    )
                    for name in names:
                        (dist / name).write_bytes(name.encode())
                    wheel = release["_preserve_release_artifacts"](
                        version, dist / names[0])
                    self.assertEqual(checkout == primary, wheel.is_relative_to(checkout))
                    shutil.rmtree(dist)
                    self.assertEqual(wheel, release["_candidate_wheel"](version))
                    preparation_path = release["_write_preparation"](version, wheel)
                    preparation = release["_check_preparation"](version)
                    acceptance_path = release["_write_candidate_acceptance"](
                        version, checkout, wheel, operation_id=None,
                        watchers=((str(checkout), "watcher"),),
                        operational_agent="sample", cost_agent="cost-sample")
                    acceptance = release["_check_candidate_acceptance"](version)
                    checkpoint_path = release["_write_acceptance_checkpoint"](
                        version, checkout, wheel, operation_id=None,
                        contract=((str(checkout), "watcher", "started", True),),
                        watchers=((str(checkout), "watcher"),),
                        operational_agent="sample", cost_agent="cost-sample")

                    def check_checkpoint():
                        return release["_check_acceptance_checkpoint"](
                            version, checkout, wheel, "sample", "cost-sample")

                    checkpoint = check_checkpoint()
                    artifacts = (
                        Path(preparation["wheel"]), Path(preparation["sdist"]),
                        *(Path(asset["path"]) for asset in preparation["installers"]),
                    )
                    for artifact in artifacts:
                        self.assertTrue(artifact.is_absolute())
                        self.assertEqual(
                            (wheel.parent / artifact.name).resolve(),
                            artifact.resolve())
                    self.assertEqual(preparation["wheel"], acceptance["wheel"])
                    manifest = release["_write_artifact_manifest"](version, preparation)
                    self.assertEqual(
                        [f"{release['_sha256'](wheel.parent / name)}  {name}"
                         for name in names],
                        manifest.read_text(encoding="utf-8").splitlines())
                    run = subprocess.run

                    def local_run(command, **kwargs):
                        if command[0] == "gh":
                            return subprocess.CompletedProcess(command, 1, "", "")
                        return run(command, **kwargs)

                    write_notes = mock.Mock()
                    with mock.patch.dict(scope, {
                        "_require_tools": lambda: None,
                        "_current_version": lambda: version,
                        "_check_publish_state": lambda _version: False,
                        "_release_notes": lambda _version: "fixture notes",
                        "_write_release_notes": write_notes,
                    }), mock.patch.object(subprocess, "run", side_effect=local_run):
                        release["publish"]()
                    uploaded = write_notes.call_args.kwargs["assets"]
                    self.assertEqual(manifest, uploaded[0])
                    self.assertEqual(
                        [(wheel.parent / name).resolve() for name in names],
                        [artifact.resolve() for artifact in uploaded[1:]])
                    for name in names:
                        artifact = wheel.parent / name
                        original = artifact.read_bytes()
                        artifact.write_bytes(b"tampered")
                        with self.subTest(tampered=name):
                            with self.assertRaisesRegex(release["ReleaseError"], "stale"):
                                release["_check_preparation"](version)
                            with self.assertRaisesRegex(release["ReleaseError"], "stale"):
                                check_checkpoint()
                            if artifact == wheel:
                                with self.assertRaisesRegex(release["ReleaseError"], "stale"):
                                    release["_check_candidate_acceptance"](version)
                        artifact.write_bytes(original)
                    for path, payload, check in (
                        (preparation_path, preparation,
                         lambda: release["_check_preparation"](version)),
                        (acceptance_path, acceptance,
                         lambda: release["_check_candidate_acceptance"](version)),
                        (checkpoint_path, checkpoint, check_checkpoint),
                    ):
                        for field in ("commit", "tag_object", "wheel", "sdist", "installers"):
                            if field not in payload:
                                continue
                            with self.subTest(receipt=path.name, field=field):
                                stale = {**payload, field: "stale"}
                                path.write_text(json.dumps(stale), encoding="utf-8")
                                with self.assertRaisesRegex(
                                        release["ReleaseError"], f"stale.*{field}"):
                                    check()
                        path.write_text(json.dumps(payload), encoding="utf-8")
                    for name in names[1:]:
                        artifact = wheel.parent / name
                        original = artifact.read_bytes()
                        artifact.unlink()
                        with self.subTest(missing=name):
                            with self.assertRaisesRegex(
                                    release["ReleaseError"], "prepared .* is missing"):
                                release["_check_preparation"](version)
                        artifact.write_bytes(original)

    def test_preparation_preserves_artifacts_outside_mutable_dist(self) -> None:
        release = runpy.run_path(str(REPOSITORY / "tools" / "release.py"))
        preserve = release["_preserve_release_artifacts"]
        candidate_wheel = release["_candidate_wheel"]
        scope = preserve.__globals__
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            wheel = root / "dist" / "agents_live-1.2.3-py3-none-any.whl"
            sdist = root / "dist" / "agents_live-1.2.3.tar.gz"
            wheel.parent.mkdir()
            wheel.write_bytes(b"accepted wheel")
            sdist.write_bytes(b"accepted sdist")
            for name in release["BOOTSTRAP_ASSETS"]:
                (wheel.parent / name).write_bytes(name.encode())
            store = root / ".git" / "release" / "artifacts-1.2.3"
            with mock.patch.dict(scope, {
                "ROOT": root,
                "_artifact_store_dir": lambda _version: store,
            }):
                preserved = preserve("1.2.3", wheel)
                wheel.write_bytes(b"later build")
                sdist.write_bytes(b"later build")
                self.assertEqual(b"accepted wheel", preserved.read_bytes())
                self.assertEqual(
                    b"accepted sdist",
                    (store / "agents_live-1.2.3.tar.gz").read_bytes())
                for name in release["BOOTSTRAP_ASSETS"]:
                    self.assertEqual(name.encode(), (store / name).read_bytes())
                self.assertEqual(preserved, candidate_wheel("1.2.3"))

    def test_post_commit_failure_retains_candidate_and_is_recoverable_with_resume(self) -> None:
        release = runpy.run_path(str(REPOSITORY / "tools" / "release.py"))
        prepare = release["prepare"]
        scope = prepare.__globals__
        version = "1.2.4"
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "repo"
            subprocess.run(["git", "init", "-q", str(root)], check=True)
            subprocess.run(["git", "-C", str(root), "config", "user.name", "Test"], check=True)
            subprocess.run(["git", "-C", str(root), "config", "user.email", "test@example.invalid"], check=True)
            subprocess.run(["git", "-C", str(root), "config", "core.autocrlf", "true"], check=True)
            subprocess.run(["git", "-C", str(root), "checkout", "-b", "main"], check=True)
            pkg = root / "src" / "agents_live"
            skill = pkg / "skill"
            skill.mkdir(parents=True)
            dist = root / "dist"
            dist.mkdir(parents=True)
            changelog_path = root / "changelog.md"
            (root / "pyproject.toml").write_text('[project]\nname = "agents-live"\nversion = "1.2.3"\n', encoding="utf-8")
            (pkg / "__init__.py").write_text('__version__ = "1.2.3"\n', encoding="utf-8")
            (skill / "VERSION").write_text('1.2.3\n', encoding="utf-8")
            changelog_path.write_text('## Unreleased\n- fix: sample\n', encoding="utf-8")
            (root / ".gitignore").write_text("dist/\n", encoding="utf-8")
            (root / ".github" / "workflows").mkdir(parents=True)
            (root / ".github" / "workflows" / "test.yml").write_text("workflow", encoding="utf-8")
            subprocess.run([
                "git", "-C", str(root), "-c", "user.name=Test",
                "-c", "user.email=test@example.invalid", "add", ".",
            ], check=True)
            subprocess.run([
                "git", "-C", str(root), "-c", "user.name=Test",
                "-c", "user.email=test@example.invalid", "commit",
                "-qm", "init",
            ], check=True)
            remote = Path(temporary) / "origin.git"
            subprocess.run(["git", "clone", "--bare", "-q", str(root), str(remote)], check=True)
            subprocess.run(["git", "-C", str(root), "remote", "add", "origin", str(remote)], check=True)
            subprocess.run(["git", "-C", str(root), "fetch", "origin", "main"], check=True)

            wheel = dist / f"agents_live-{version}-py3-none-any.whl"
            sdist = dist / f"agents_live-{version}.tar.gz"
            wheel.write_bytes(b"wheel bytes")
            sdist.write_bytes(b"sdist bytes")
            for name in release["BOOTSTRAP_ASSETS"]:
                (dist / name).write_bytes(name.encode())

            release_files = (
                root / "pyproject.toml",
                changelog_path,
                pkg / "__init__.py",
                skill / "VERSION",
            )

            def update_versions(_current_v, target_v):
                (root / "pyproject.toml").write_text(f'[project]\nname = "agents-live"\nversion = "{target_v}"\n', encoding="utf-8")
                (pkg / "__init__.py").write_text(f'__version__ = "{target_v}"\n', encoding="utf-8")
                (skill / "VERSION").write_text(f'{target_v}\n', encoding="utf-8")
                changelog_path.write_text(f'## {target_v}\n- fix: sample\n', encoding="utf-8")

            with mock.patch.dict(scope, {
                "ROOT": root,
                "PYPROJECT": root / "pyproject.toml",
                "RELEASE_FILES": release_files,
                "_require_tools": lambda: None,
                "_check_bump": lambda _bump: "patch",
                "_gate_commands": lambda: [],
                "_update_versions": update_versions,
                "_write_preparation": mock.Mock(side_effect=OSError("disk error")),
            }):
                with self.assertRaises(release["ReleaseError"]) as exc:
                    prepare("patch")
                self.assertIn("post-commit preparation failed", str(exc.exception))
                self.assertIn("--prepare --bump patch --resume --yes", str(exc.exception))
                self.assertIn("abandon this candidate", str(exc.exception))

            candidate_branch = release["_candidate_branch"](version)
            current_branch = subprocess.run(
                ["git", "-C", str(root), "branch", "--show-current"],
                capture_output=True, text=True, check=True).stdout.strip()
            self.assertEqual(candidate_branch, current_branch)
            tag_commit = subprocess.run(
                ["git", "-C", str(root), "rev-parse", f"v{version}^{{commit}}"],
                capture_output=True, text=True, check=True).stdout.strip()
            head_commit = subprocess.run(
                ["git", "-C", str(root), "rev-parse", "HEAD"],
                capture_output=True, text=True, check=True).stdout.strip()
            self.assertEqual(head_commit, tag_commit)
            self.assertFalse(release["_preparation_path"](version).is_file())

            with mock.patch.dict(scope, {
                "ROOT": root,
                "PYPROJECT": root / "pyproject.toml",
                "RELEASE_FILES": release_files,
                "_require_tools": lambda: None,
                "_check_bump": lambda _bump: "patch",
            }):
                with self.assertRaises(release["ReleaseError"]) as exc:
                    prepare("patch")
                self.assertIn("currently on candidate branch", str(exc.exception))
                self.assertIn("--resume", str(exc.exception))

            gate = [sys.executable, "-c", "from pathlib import Path; Path('dist/gate-passed').touch()"]
            with mock.patch.dict(scope, {
                "ROOT": root,
                "PYPROJECT": root / "pyproject.toml",
                "RELEASE_FILES": release_files,
                "_require_tools": lambda: None,
                "_check_bump": lambda _bump: "patch",
                "_gate_commands": lambda: [gate],
            }):
                preserved = release["_candidate_wheel"](version)
                original_bytes = preserved.read_bytes()
                with mock.patch.dict(scope, {
                    "_gate_commands": lambda: [[sys.executable, "-c", "raise SystemExit(7)"]],
                }):
                    with self.assertRaisesRegex(release["ReleaseError"], "post-commit preparation failed"):
                        prepare("patch", resume=True)
                self.assertFalse(release["_preparation_path"](version).exists())
                self.assertEqual(original_bytes, preserved.read_bytes())
                copy = shutil.copy2

                def interrupted_copy(source, destination):
                    if Path(source).suffix == ".gz":
                        raise OSError("interrupted artifact copy")
                    return copy(source, destination)

                with mock.patch.object(shutil, "copy2", side_effect=interrupted_copy):
                    with self.assertRaisesRegex(release["ReleaseError"], "interrupted artifact copy"):
                        prepare("patch", resume=True)
                self.assertFalse(release["_preparation_path"](version).exists())
                self.assertEqual(original_bytes, preserved.read_bytes())
                self.assertEqual(head_commit, release["_git"]("rev-parse", "HEAD"))
                self.assertEqual(tag_commit, release["_git"]("rev-parse", f"v{version}^{{commit}}"))
                prepare("patch", resume=True)
                receipt = release["_check_preparation"](version)
                self.assertTrue(receipt["prepared"])
                self.assertEqual(version, receipt["version"])
                self.assertEqual([gate], receipt["gates"])
                self.assertTrue((dist / "gate-passed").exists())
                retained = list(preserved.parent.parent.glob(f"retained-{version}-*/artifacts/{preserved.name}"))
                self.assertTrue(retained)
                self.assertTrue(all(path.read_bytes() == original_bytes for path in retained))
                (dist / "gate-passed").unlink()
                prepare("patch", resume=True)
                self.assertFalse((dist / "gate-passed").exists())
                self.assertEqual(receipt, release["_check_preparation"](version))
                subprocess.run(["git", "-C", str(root), "push", "origin", f"v{version}"], check=True)
                with self.assertRaisesRegex(release["ReleaseError"], "already remote"):
                    prepare("patch", resume=True)
                self.assertEqual(receipt, release["_check_preparation"](version))

    def test_post_commit_failure_during_tag_creation_retains_commit_and_resumes(self) -> None:
        release = runpy.run_path(str(REPOSITORY / "tools" / "release.py"))
        prepare = release["prepare"]
        scope = prepare.__globals__
        version = "1.2.4"
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "repo"
            subprocess.run(["git", "init", "-q", str(root)], check=True)
            subprocess.run(["git", "-C", str(root), "config", "user.name", "Test"], check=True)
            subprocess.run(["git", "-C", str(root), "config", "user.email", "test@example.invalid"], check=True)
            subprocess.run(["git", "-C", str(root), "config", "core.autocrlf", "true"], check=True)
            subprocess.run(["git", "-C", str(root), "checkout", "-b", "main"], check=True)
            pkg = root / "src" / "agents_live"
            skill = pkg / "skill"
            skill.mkdir(parents=True)
            dist = root / "dist"
            dist.mkdir(parents=True)
            changelog_path = root / "changelog.md"
            (root / "pyproject.toml").write_text('[project]\nname = "agents-live"\nversion = "1.2.3"\n', encoding="utf-8")
            (pkg / "__init__.py").write_text('__version__ = "1.2.3"\n', encoding="utf-8")
            (skill / "VERSION").write_text('1.2.3\n', encoding="utf-8")
            changelog_path.write_text('## Unreleased\n- fix: sample\n', encoding="utf-8")
            (root / ".gitignore").write_text("dist/\n", encoding="utf-8")
            (root / ".github" / "workflows").mkdir(parents=True)
            (root / ".github" / "workflows" / "test.yml").write_text("workflow", encoding="utf-8")
            subprocess.run([
                "git", "-C", str(root), "-c", "user.name=Test",
                "-c", "user.email=test@example.invalid", "add", ".",
            ], check=True)
            subprocess.run([
                "git", "-C", str(root), "-c", "user.name=Test",
                "-c", "user.email=test@example.invalid", "commit",
                "-qm", "init",
            ], check=True)
            remote = Path(temporary) / "origin.git"
            subprocess.run(["git", "clone", "--bare", "-q", str(root), str(remote)], check=True)
            subprocess.run(["git", "-C", str(root), "remote", "add", "origin", str(remote)], check=True)
            subprocess.run(["git", "-C", str(root), "fetch", "origin", "main"], check=True)

            wheel = dist / f"agents_live-{version}-py3-none-any.whl"
            sdist = dist / f"agents_live-{version}.tar.gz"
            wheel.write_bytes(b"wheel bytes")
            sdist.write_bytes(b"sdist bytes")
            for name in release["BOOTSTRAP_ASSETS"]:
                (dist / name).write_bytes(name.encode())

            release_files = (
                root / "pyproject.toml",
                changelog_path,
                pkg / "__init__.py",
                skill / "VERSION",
            )

            def update_versions(_current_v, target_v):
                (root / "pyproject.toml").write_text(f'[project]\nname = "agents-live"\nversion = "{target_v}"\n', encoding="utf-8")
                (pkg / "__init__.py").write_text(f'__version__ = "{target_v}"\n', encoding="utf-8")
                (skill / "VERSION").write_text(f'{target_v}\n', encoding="utf-8")
                changelog_path.write_text(f'## {target_v}\n- fix: sample\n', encoding="utf-8")

            original_run = release["_run"]

            def fail_tag_run(cmd, **kwargs):
                if cmd[:2] == ["git", "tag"]:
                    raise subprocess.CalledProcessError(1, cmd, "tagging failed")
                return original_run(cmd, **kwargs)

            with mock.patch.dict(scope, {
                "ROOT": root,
                "PYPROJECT": root / "pyproject.toml",
                "RELEASE_FILES": release_files,
                "_require_tools": lambda: None,
                "_check_bump": lambda _bump: "patch",
                "_gate_commands": lambda: [],
                "_update_versions": update_versions,
                "_run": fail_tag_run,
            }):
                with self.assertRaises(release["ReleaseError"]) as exc:
                    prepare("patch")
                self.assertIn("post-commit preparation failed", str(exc.exception))
                self.assertIn("--prepare --bump patch --resume --yes", str(exc.exception))

            candidate_branch = release["_candidate_branch"](version)
            current_branch = subprocess.run(
                ["git", "-C", str(root), "branch", "--show-current"],
                capture_output=True, text=True, check=True).stdout.strip()
            self.assertEqual(candidate_branch, current_branch)
            tag_check = subprocess.run(
                ["git", "-C", str(root), "show-ref", "--verify", "--quiet", f"refs/tags/v{version}"],
                check=False)
            self.assertNotEqual(0, tag_check.returncode)

            with mock.patch.dict(scope, {
                "ROOT": root,
                "PYPROJECT": root / "pyproject.toml",
                "RELEASE_FILES": release_files,
                "_require_tools": lambda: None,
                "_check_bump": lambda _bump: "patch",
                "_gate_commands": lambda: [[sys.executable, "-c", "print('recovery gate')"]],
            }):
                subprocess.run(["git", "-C", str(root), "tag", f"v{version}"], check=True)
                with self.assertRaisesRegex(release["ReleaseError"], "must be annotated"):
                    prepare("patch", resume=True)
                self.assertEqual("commit", release["_git"]("cat-file", "-t", f"v{version}"))
                subprocess.run(["git", "-C", str(root), "tag", "-d", f"v{version}"], check=True)
                subprocess.run([
                    "git", "-C", str(root), "tag", "-a", f"v{version}", "HEAD^", "-m", "wrong candidate",
                ], check=True)
                wrong_tag = release["_git"]("rev-parse", f"refs/tags/v{version}")
                with self.assertRaisesRegex(release["ReleaseError"], "not candidate commit"):
                    prepare("patch", resume=True)
                self.assertEqual(wrong_tag, release["_git"]("rev-parse", f"refs/tags/v{version}"))
                subprocess.run(["git", "-C", str(root), "tag", "-d", f"v{version}"], check=True)
                prepare("patch", resume=True)
                receipt = release["_check_preparation"](version)
                self.assertTrue(receipt["prepared"])
                tag_commit = subprocess.run(
                    ["git", "-C", str(root), "rev-parse", f"v{version}^{{commit}}"],
                    capture_output=True, text=True, check=True).stdout.strip()
                self.assertTrue(tag_commit)

    def test_check_preparation_diagnoses_missing_receipt_with_recovery_options(self) -> None:
        release = runpy.run_path(str(REPOSITORY / "tools" / "release.py"))
        check = release["_check_preparation"]
        scope = check.__globals__
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            with mock.patch.dict(scope, {
                "_preparation_path": lambda _version: root / "missing.json",
            }):
                with self.assertRaises(release["ReleaseError"]) as exc:
                    check("1.2.3")
                self.assertIn("has no gate receipt", str(exc.exception))
                self.assertIn("--prepare --resume --yes", str(exc.exception))
                self.assertIn("abandon this candidate", str(exc.exception))

    def test_candidate_acceptance_receipt_binds_commit_and_wheel(self) -> None:
        release = runpy.run_path(str(REPOSITORY / "tools" / "release.py"))
        check = release["_check_candidate_acceptance"]
        scope = check.__globals__
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            wheel = root / "dist" / "agents_live-1.2.3-py3-none-any.whl"
            wheel.parent.mkdir()
            wheel.write_bytes(b"candidate wheel")
            receipt = root / "git" / "acceptance-1.2.3.json"
            receipt.parent.mkdir()
            expected = {
                "schema": release["ACCEPTANCE_SCHEMA"],
                "accepted": True,
                "version": "1.2.3",
                "tag": "v1.2.3",
                "tag_object": "annotated-tag-object",
                "commit": "candidate-commit",
                "wheel": wheel.resolve().as_posix(),
                "wheel_sha256": release["_sha256"](wheel),
                "platform": "test-platform",
                "python_version": "3.12.0",
                "workflow_sha256": "workflow-digest",
                "operational": True,
                "operational_agent": "sample-123",
                "cost_agent": "cost-agent-456",
            }
            receipt.write_text(json.dumps(expected), encoding="utf-8")
            with mock.patch.dict(scope, {
                "ROOT": root,
                "_acceptance_path": lambda _version: receipt,
                "_candidate_wheel": lambda _version: wheel,
                "_evidence_identity": lambda: {
                    "platform": "test-platform",
                    "python_version": "3.12.0",
                    "workflow_sha256": "workflow-digest",
                },
                "_git": lambda *args: (
                    "annotated-tag-object"
                    if args == ("rev-parse", "refs/tags/v1.2.3")
                    else "candidate-commit"),
            }):
                self.assertEqual(expected, check("1.2.3"))
                for field in (
                    "platform", "python_version", "workflow_sha256"):
                    with self.subTest(field=field):
                        stale = dict(expected)
                        stale[field] = "stale"
                        receipt.write_text(json.dumps(stale), encoding="utf-8")
                        with self.assertRaisesRegex(
                                release["ReleaseError"], f"stale.*{field}"):
                            check("1.2.3")
                receipt.write_text(json.dumps(expected), encoding="utf-8")
                expected["tag_object"] = "stale-tag-object"
                receipt.write_text(json.dumps(expected), encoding="utf-8")
                with self.assertRaisesRegex(
                        release["ReleaseError"], "stale.*tag_object"):
                    check("1.2.3")
                expected["tag_object"] = "annotated-tag-object"
                expected["wheel_sha256"] = "stale"
                receipt.write_text(json.dumps(expected), encoding="utf-8")
                with self.assertRaisesRegex(
                        release["ReleaseError"], "stale.*wheel_sha256"):
                    check("1.2.3")

    def test_candidate_status_contract_rejects_malformed_rows(self) -> None:
        release = runpy.run_path(str(REPOSITORY / "tools" / "release.py"))
        contract = release["_status_contract"]
        valid = {
            "repository": "C:/repo",
            "identifier": "sample-123",
            "state": "started",
            "loadable": True,
        }
        for payload in (
            {"ok": True, "agents": [valid, "malformed"]},
            {"ok": True, "repos": [{
                "name": "selected",
                "ok": True,
                "result": {"ok": True, "agents": [valid, 42]},
            }]},
            {"ok": True, "agents": [{
                "repository": "C:/repo",
                "identifier": "sample-123",
                "state": "started",
                "loadable": "yes",
            }]},
        ):
            with self.subTest(payload=payload):
                with self.assertRaisesRegex(
                        release["ReleaseError"],
                        "non-object agent row|malformed agent row"):
                    contract(payload)

    def test_candidate_resume_reuses_only_a_matching_upgrade_checkpoint(
            self) -> None:
        release = runpy.run_path(str(REPOSITORY / "tools" / "release.py"))
        accept = release["accept_candidate"]
        scope = accept.__globals__
        status = {"ok": True, "agents": [{
            "repository": "C:/repo",
            "identifier": "sample-123",
            "state": "started",
            "loadable": True,
            "execution": {"watch": "src/** debounce 1s"},
            "is_owner": True,
            "ownership_available": True,
        }]}
        doctor = {"ok": True, "checks": []}
        finish = mock.Mock(return_value=Path("acceptance.json"))
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            wheel = root / "candidate.whl"
            wheel.write_bytes(b"wheel")
            checkpoint = root / "checkpoint.json"
            checkpoint.write_text("{}", encoding="utf-8")
            replacement = mock.Mock()
            with mock.patch.dict(scope, {
                "_require_tools": lambda: None,
                "_current_version": lambda: "1.2.3",
                "_check_publish_state": lambda _version: True,
                "_check_preparation": lambda _version: {"prepared": True},
                "_acceptance_path": lambda _version: root / "acceptance.json",
                "_checkpoint_path": lambda _version: checkpoint,
                "_candidate_wheel": lambda _version: wheel,
                "_installed_version": lambda: "1.2.3",
                "_run_operational_acceptance": mock.Mock(),
                "_check_acceptance_checkpoint": lambda *_args: {
                    "operation_id": None,
                    "contract": [["C:/repo", "sample-123", "started", True]],
                    "watchers": [["C:/repo", "sample-123"]],
                },
                "_installed_all_json": mock.Mock(side_effect=(status, doctor)),
                "_installed_json": mock.Mock(return_value=status),
                "_installed_run": replacement,
                "_finish_operational_acceptance": finish,
            }):
                accept(
                    root, "sample-123", "cost-agent-456", resume=True)
            replacement.assert_not_called()
            finish.assert_called_once_with(
                "1.2.3", root.resolve(), wheel,
                operation_id=None,
                before_contract=(
                    ("C:/repo", "sample-123", "started", True),),
                watchers=(("C:/repo", "sample-123"),),
                operational_agent="sample-123",
                cost_agent="cost-agent-456")
            self.assertFalse(checkpoint.exists())

    def test_candidate_resume_rejects_watcher_drift(self) -> None:
        release = runpy.run_path(str(REPOSITORY / "tools" / "release.py"))
        accept = release["accept_candidate"]
        scope = accept.__globals__
        status = {"ok": True, "agents": [{
            "repository": "C:/repo", "identifier": "sample-123",
            "state": "started", "loadable": True,
            "execution": {"watch": None},
        }]}
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            wheel = root / "candidate.whl"
            wheel.write_bytes(b"wheel")
            checkpoint = root / "checkpoint.json"
            checkpoint.write_text("{}", encoding="utf-8")
            operational = mock.Mock()
            with mock.patch.dict(scope, {
                "_require_tools": lambda: None,
                "_current_version": lambda: "1.2.3",
                "_check_publish_state": lambda _version: True,
                "_check_preparation": lambda _version: {"prepared": True},
                "_acceptance_path": lambda _version: root / "acceptance.json",
                "_checkpoint_path": lambda _version: checkpoint,
                "_candidate_wheel": lambda _version: wheel,
                "_installed_version": lambda: "1.2.3",
                "_run_operational_acceptance": operational,
                "_check_acceptance_checkpoint": lambda *_args: {
                    "operation_id": None,
                    "contract": [["C:/repo", "sample-123", "started", True]],
                    "watchers": [["C:/repo", "sample-123"]],
                },
                "_installed_all_json": mock.Mock(side_effect=(
                    status, {"ok": True})),
                "_installed_json": mock.Mock(return_value=status),
            }):
                with self.assertRaisesRegex(
                        release["ReleaseError"], "watchers changed"):
                    accept(
                        root, "sample-123", "cost-agent-456", resume=True)
            self.assertEqual(1, operational.call_count)

    def test_operational_acceptance_rejects_final_watcher_drift(self) -> None:
        release = runpy.run_path(str(REPOSITORY / "tools" / "release.py"))
        finish = release["_finish_operational_acceptance"]
        scope = finish.__globals__
        status = {"ok": True, "agents": [{
            "repository": "C:/repo", "identifier": "sample-123",
            "state": "started", "loadable": True,
            "execution": {"watch": None},
        }]}
        write = mock.Mock()
        with mock.patch.dict(scope, {
            "_run_operational_acceptance": mock.Mock(),
            "_installed_all_json": mock.Mock(side_effect=(
                status, {"ok": True})),
            "_installed_json": mock.Mock(return_value=status),
            "_write_candidate_acceptance": write,
        }):
            with self.assertRaisesRegex(
                    release["ReleaseError"], "representative watchers"):
                finish(
                    "1.2.3", Path("C:/repo"), Path("candidate.whl"),
                    operation_id=None,
                    before_contract=(
                        ("C:/repo", "sample-123", "started", True),),
                    watchers=(("C:/repo", "sample-123"),),
                    operational_agent="sample-123",
                    cost_agent="cost-agent-456")
        write.assert_not_called()

    def test_candidate_checkpoint_rejects_malformed_baselines(self) -> None:
        release = runpy.run_path(str(REPOSITORY / "tools" / "release.py"))
        check = release["_check_acceptance_checkpoint"]
        scope = check.__globals__
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            wheel = root / "candidate.whl"
            wheel.write_bytes(b"wheel")
            checkpoint = root / "checkpoint.json"
            base = {
                "schema": release["CHECKPOINT_SCHEMA"],
                "phase": "upgrade-complete",
                "version": "1.2.3",
                "tag": "v1.2.3",
                "tag_object": "tag-object",
                "commit": "candidate",
                "base_commit": "base",
                "wheel": "candidate.whl",
                "wheel_sha256": release["_sha256"](wheel),
                "sdist": "candidate.tar.gz",
                "sdist_sha256": "sdist-hash",
                "repo": str(root),
                "platform": sys.platform,
                "operational_agent": "sample-123",
                "cost_agent": "cost-agent-456",
                "operation_id": None,
            }
            with mock.patch.dict(scope, {
                "_checkpoint_path": lambda _version: checkpoint,
                "_release_identity": lambda *_args: {
                    key: base[key] for key in (
                        "version", "tag", "tag_object", "commit",
                        "base_commit", "wheel", "wheel_sha256",
                        "sdist", "sdist_sha256")
                },
            }):
                for contract, watchers in (
                    (["not-a-row"], [["C:/repo", "sample-123"]]),
                    ([ ["C:/repo", "sample-123", "started", True] ], [42]),
                ):
                    payload = {**base, "contract": contract, "watchers": watchers}
                    checkpoint.write_text(json.dumps(payload), encoding="utf-8")
                    with self.assertRaisesRegex(
                            release["ReleaseError"], "malformed"):
                        check(
                            "1.2.3", root, wheel,
                            "sample-123", "cost-agent-456")
                payload = {
                    **base,
                    "contract": [["C:/repo", "sample-123", "started", True]],
                    "watchers": [["C:/repo", "sample-123"]],
                    "operation_id": "abc123",
                }
                checkpoint.write_text(json.dumps(payload), encoding="utf-8")
                with self.assertRaisesRegex(
                        release["ReleaseError"], "retired deferred"):
                    check(
                        "1.2.3", root, wheel,
                        "sample-123", "cost-agent-456")

    def test_failed_candidate_rerun_invalidates_previous_receipt(self) -> None:
        release = runpy.run_path(str(REPOSITORY / "tools" / "release.py"))
        accept = release["accept_candidate"]
        scope = accept.__globals__
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            receipt = root / "acceptance.json"
            receipt.write_text('{"accepted":true}', encoding="utf-8")
            wheel = root / "candidate.whl"
            wheel.write_bytes(b"wheel")
            with mock.patch.dict(scope, {
                "_require_tools": lambda: None,
                "_current_version": lambda: "1.2.3",
                "_check_publish_state": lambda _version: True,
                "_check_preparation": lambda _version: {"prepared": True},
                "_acceptance_path": lambda _version: receipt,
                "_candidate_wheel": lambda _version: wheel,
                "_installed_version": lambda: "0.0.0",
            }):
                with self.assertRaisesRegex(
                        release["ReleaseError"], "installed tool is 0.0.0"):
                    accept(root, "sample-123", "cost-agent-456")
            self.assertFalse(receipt.exists())

    def test_candidate_rerun_invalidates_receipt_before_state_check(self) -> None:
        release = runpy.run_path(str(REPOSITORY / "tools" / "release.py"))
        accept = release["accept_candidate"]
        scope = accept.__globals__
        with tempfile.TemporaryDirectory() as temporary:
            receipt = Path(temporary) / "acceptance.json"
            receipt.write_text('{"accepted":true}', encoding="utf-8")
            with mock.patch.dict(scope, {
                "_require_tools": lambda: None,
                "_current_version": lambda: "1.2.3",
                "_acceptance_path": lambda _version: receipt,
                "_check_publish_state": mock.Mock(
                    side_effect=release["ReleaseError"]("state changed")),
            }):
                with self.assertRaisesRegex(
                        release["ReleaseError"], "state changed"):
                    accept(Path(temporary), "sample-123", "cost-agent-456")
            self.assertFalse(receipt.exists())

    def test_operational_acceptance_uses_uv_script_and_pinned_cli(self) -> None:
        release = runpy.run_path(str(REPOSITORY / "tools" / "release.py"))
        run_operational = release["_run_operational_acceptance"]
        scope = run_operational.__globals__
        commands: list[list[str]] = []
        with mock.patch.dict(scope, {
            "_installed_cli": lambda: "C:/uv/tools/agents-live/agents-live.exe",
            "_run": lambda command, **_kwargs: commands.append(command) or "",
        }):
            run_operational(
                Path("C:/repo"), "sample-123", "cost-agent-456")
            self.assertEqual([
                "uv", "run", "--script", "tools/candidate-operational.py",
                "--cli", "C:/uv/tools/agents-live/agents-live.exe",
                "--repo", str(Path("C:/repo")),
                "--agent", "sample-123",
                "--cost-agent", "cost-agent-456",
            ], commands[0])
            commands.clear()
            run_operational(
                Path("C:/repo"), "sample-123", "cost-agent-456",
                preflight=True)
            self.assertEqual("--preflight", commands[0][-1])

    def test_candidate_preflight_reuses_acceptance_checks(self) -> None:
        release = runpy.run_path(str(REPOSITORY / "tools" / "release.py"))
        preflight = release["candidate_preflight"]
        scope = preflight.__globals__
        operational = mock.Mock()
        with tempfile.TemporaryDirectory() as temporary, mock.patch.dict(scope, {
            "_require_tools": mock.Mock(),
            "_run_operational_acceptance": operational,
        }):
            repository = Path(temporary)
            preflight(repository, "sample-123", "cost-agent-456")
        operational.assert_called_once_with(
            repository.resolve(), "sample-123", "cost-agent-456",
            preflight=True)

    def test_candidate_preflight_rejects_missing_repository(self) -> None:
        release = runpy.run_path(str(REPOSITORY / "tools" / "release.py"))
        preflight = release["candidate_preflight"]
        scope = preflight.__globals__
        with mock.patch.dict(scope, {"_require_tools": mock.Mock()}):
            with self.assertRaisesRegex(
                    release["ReleaseError"], "repository does not exist"):
                preflight(Path("missing-repository"), "sample", "cost")

    def test_local_deploy_preserves_dashboard_ports_and_repositories(self) -> None:
        script = runpy.run_path(
            str(REPOSITORY / "tools" / "local-deploy.py"))
        scope = script["_dashboards"].__globals__
        commands = {
            100: "agents-live --repo C:\\Users\\name\\My Repo dashboard --dev",
            200: "agents-live dashboard --all-repos --open",
        }
        with mock.patch.dict(scope, {
            "_dashboard_modes": lambda pid: tuple(
                flag for flag in ("--all-repos", "--dev", "--open")
                if flag in commands[pid]),
        }):
            dashboards = script["_dashboards"](
                "PORT  URL                    PID  ANSWERING  STARTED  REPOSITORY\n"
                "8231  http://127.0.0.1:8231  100  yes        now      C:\\Users\\name\\My Repo\n"
                "8247  200  yes        now      -\n"
            )
        self.assertEqual([
            (8231, 100, "C:\\Users\\name\\My Repo", ("--dev",)),
            (8247, 200, None, ("--all-repos", "--open")),
        ], [
            (item.port, item.pid, item.repository, item.modes)
            for item in dashboards
        ])

    def test_local_deploy_reports_streamed_child_failure(self) -> None:
        script = runpy.run_path(str(REPOSITORY / "tools" / "local-deploy.py"))
        with self.assertRaisesRegex(script["LocalDeployError"], "exited 17"):
            script["_run"]([sys.executable, "-c", "raise SystemExit(17)"])

    def test_local_deploy_script_starts_in_an_isolated_environment(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            completed = subprocess.run(
                [
                    "uv", "run", "--cache-dir", temporary,
                    "--script", "tools/local-deploy.py", "--help",
                ],
                cwd=REPOSITORY,
                env={
                    **os.environ,
                    "VIRTUAL_ENV": "",
                    "PYTHONPATH": "",
                },
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
            )
        self.assertEqual(0, completed.returncode, completed.stderr)
        self.assertIn("--repo", completed.stdout)
        self.assertIn("--rc", completed.stdout)

    def test_local_deploy_accepts_rc_release_lines(self) -> None:
        script = runpy.run_path(str(REPOSITORY / "tools" / "local-deploy.py"))
        self.assertEqual((6, 9, 2), script["_version_tuple"]("6.9.2rc2"))
        for invalid in ("6.9.2rc", "6.9.2garbage", "6.9.2rc2junk"):
            with self.subTest(version=invalid), self.assertRaises(
                    script["LocalDeployError"]):
                script["_version_tuple"](invalid)

    def test_local_deploy_rejects_an_implicit_version_downgrade(self) -> None:
        script = runpy.run_path(
            str(REPOSITORY / "tools" / "local-deploy.py"))
        deploy = script["deploy"]
        scope = deploy.__globals__
        with mock.patch.dict(scope, {
            "_synchronize": lambda: "abc123",
            "_release_configuration": lambda: ("main", "1.2.2"),
            "_requested_rc": lambda *args, **kwargs: "1.2.2rc1",
        }), mock.patch.dict(scope["RELEASE"], {
            "_installed_version": lambda: "1.2.3",
        }):
            with self.assertRaisesRegex(
                    script["LocalDeployError"], "pass --allow-downgrade"):
                deploy(Path("C:/repo"), rc="1.2.2rc1")

    def test_local_deploy_rc_retains_bytes_across_failed_readiness(self) -> None:
        script = runpy.run_path(str(REPOSITORY / "tools" / "local-deploy.py"))
        scope = script["_prepare_artifact"].__globals__
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            wheel = root / "agents_live-6.9.2rc2-py3-none-any.whl"
            wheel.write_bytes(b"immutable candidate")
            digest = script["RELEASE"]["_sha256"](wheel)
            build = mock.Mock(return_value=(wheel, digest))
            ready = mock.Mock(side_effect=script["LocalDeployError"]("readiness failed"))
            with mock.patch.dict(scope, {
                "_state_directory": lambda: root,
                "_build_new_artifact": build,
                "_run": ready,
                "_require_unchanged_checkout": mock.Mock(),
            }):
                with self.assertRaisesRegex(script["LocalDeployError"], "readiness failed"):
                    script["_prepare_artifact"]("first-commit", "6.9.2rc2")
                state = root / "candidates" / "6.9.2rc2"
                self.assertFalse((state / "preparation.json").exists())
                self.assertFalse((state / "prepare.lock").exists())
                ready.side_effect = None
                self.assertEqual((wheel, digest), script["_prepare_artifact"](
                    "first-commit", "6.9.2rc2"))
                self.assertEqual((wheel, digest), script["_prepare_artifact"](
                    "first-commit", "6.9.2rc2"))
                build.assert_called_once()
                self.assertEqual(2, ready.call_count)
                self.assertEqual("first-commit", json.loads(
                    (state / "preparation.json").read_text())["commit"])
                with self.assertRaisesRegex(script["LocalDeployError"], "different source"):
                    script["_prepare_artifact"]("changed-commit", "6.9.2rc2")
                wheel.write_bytes(b"modified candidate")
                with self.assertRaisesRegex(script["LocalDeployError"], "identity changed"):
                    script["_prepare_artifact"]("first-commit", "6.9.2rc2")
                build.assert_called_once()

    def test_local_deploy_rc_cli_rejects_unreserved_candidates(self) -> None:
        script = runpy.run_path(str(REPOSITORY / "tools" / "local-deploy.py"))
        scope = script["main"].__globals__
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            cycles = root / "cycles.toml"
            cycles.write_text(
                '[cycles."6.9.2"]\nnext_rc = "6.9.2rc2"\n'
                '[cycles."6.9.2".history."6.9.2rc1"]\nstatus = "rejected"\n',
                encoding="utf-8")
            prepare = mock.Mock(side_effect=script["LocalDeployError"]("reached preparation"))
            with mock.patch.dict(scope, {
                "CYCLES": cycles,
                "_synchronize": lambda: "commit",
                "_release_configuration": lambda: ("main", "6.9.2"),
                "_prepare_candidate": prepare,
            }), mock.patch.dict(scope["RELEASE"], {"_installed_version": lambda: "6.9.1"}):
                for version in ("6.9.2rc1", "6.9.2rc3", "6.9.3rc2", "../rc2"):
                    with self.subTest(version=version), mock.patch.object(
                            sys, "argv", ["local-deploy.py", "--repo", str(root), "--rc", version]):
                        with self.assertRaises(script["LocalDeployError"]):
                            script["main"]()
                prepare.assert_not_called()
                with mock.patch.object(sys, "argv", [
                    "local-deploy.py", "--repo", str(root), "--rc", "6.9.2rc2",
                ]), self.assertRaisesRegex(script["LocalDeployError"], "reached preparation"):
                    script["main"]()
                prepare.assert_called_once()
                self.assertEqual(("commit", "6.9.2rc2"), prepare.call_args.args[:2])

    def test_release_report_keeps_all_work_and_publication_evidence_separate(self) -> None:
        script = runpy.run_path(str(REPOSITORY / "tools" / "release-report.py"))
        render = script["_render"]
        cycle = {"branch": "main", "next_rc": "1.2.3rc3", "selected_rc": "1.2.3rc2",
                 "issues": {"decision_needed": [395]},
                 "history": {"1.2.3rc1": {"status": "rejected", "evidence": "retained"}}}
        config = {"schema": 2, "development_branch": "main", "cycles": {"1.2.3": cycle}}
        published = False
        attempts = [{"attempt": "1.2.3rc2", "state": "prepared"}]

        def response(*arguments):
            if arguments[1] == "repo":
                return {"nameWithOwner": "owner/repository"}
            if arguments[1] == "release":
                return [{"tagName": "v1.2.3" if published else "v1.2.2",
                         "isDraft": False, "isPrerelease": False}]
            if arguments[1] == "issue":
                return [{"number": 395, "title": "Release decision", "state": "OPEN"}]
            return [{"number": 400, "title": "Unrelated ongoing work", "headRefName": "feature",
                     "baseRefName": "other", "statusCheckRollup": []}]

        with mock.patch.dict(render.__globals__, {
                "_json": response, "_run": lambda *_: "1.2.3rc2",
                "_retained_inventory": lambda: {"local_candidates": [{"attempt": "1.2.3rc1", "state": "local-deployed"}], "retained_cycles": ["1.2.3", "1.2.2"]},
                "_sha": lambda *_: "a" * 40, "_local_attempts": lambda _: attempts}):
            moment = datetime(2026, 9, 19, tzinfo=timezone.utc)
            report = render(config, moment)
            result = json.loads(render(config, moment, as_json=True))
            self.assertEqual("RC prepared", result["cycles"]["1.2.3"]["state"])
            self.assertIn("decision_needed", report)
            self.assertIn("Readiness: RC prepared.", report)
            self.assertIn("Blocker:", report)
            self.assertIn("Next action:", report)
            self.assertLess(report.index("## Readiness, blockers, and next actions"),
                            report.index("| Target | Source branch | Source commit |"))
            self.assertIn("#395", report)
            self.assertIn("#400", report)
            self.assertIn("rejected: retained", report)
            self.assertIn("local-deployed", report)
            self.assertEqual(["1.2.2"], result["unconfigured_retained_cycles"])
            self.assertFalse(result["cycles"]["1.2.3"]["approval_valid"])
            attempts.append({"attempt": "1.2.3-final-1", "state": "finalized"})
            result = json.loads(render(config, moment, as_json=True))
            self.assertFalse(result["cycles"]["1.2.3"]["github_published"])
            self.assertEqual("not-verified", result["cycles"]["1.2.3"]["pypi_status"])
            published = True
            result = json.loads(render(config, moment, as_json=True))
            published_report = render(config, moment)
            self.assertEqual("published", result["cycles"]["1.2.3"]["state"])
            self.assertIn("Blocker: None; this cycle is published.", published_report)
            self.assertIn("Continue later runtime work in a subsequent development cycle", published_report)
            self.assertEqual([], result["next_actions"])
            self.assertEqual("not-verified", result["cycles"]["1.2.3"]["pypi_status"])

    def test_release_report_refuses_truncated_work_inventory(self) -> None:
        script = runpy.run_path(str(REPOSITORY / "tools" / "release-report.py"))
        render = script["_render"]
        with mock.patch.dict(render.__globals__, {"_json": lambda *args: (
                {"nameWithOwner": "owner/repository"} if args[1] == "repo" else [{}] * 1000)}):
            with self.assertRaisesRegex(script["ReportError"], "incomplete"):
                render({"schema": 2, "cycles": {"1.2.3": {}}}, datetime.now(timezone.utc))

    def test_local_deploy_synchronizes_the_configured_release_branch(self) -> None:
        script = runpy.run_path(
            str(REPOSITORY / "tools" / "local-deploy.py"))
        synchronize = script["_synchronize"]
        scope = synchronize.__globals__
        commands = []

        def git(*args):
            responses = {
                ("status", "--porcelain"): "",
                ("branch", "--show-current"): "main",
                ("rev-parse", "HEAD"): "abc123",
                ("rev-parse", "origin/main"): "abc123",
            }
            return responses[args]

        with mock.patch.dict(scope, {
            "_git": git,
            "_release_configuration": lambda: ("main", "6.7.0"),
            "_run": lambda command, **_kwargs: commands.append(command),
        }):
            self.assertEqual("abc123", synchronize())
        self.assertEqual([
            "git", "pull", "--ff-only", "origin", "main",
        ], commands[0])

    def test_recorded_rc_is_recoverable_but_cannot_be_prepared_again(self):
        script = runpy.run_path(str(REPOSITORY / "tools" / "local-deploy.py"))
        select_rc = script["_requested_rc"]
        with tempfile.TemporaryDirectory() as temporary:
            channels = Path(temporary) / "channels.toml"
            channels.write_text(
                '[cycles."1.2.3"]\n'
                'next_rc = "1.2.3rc5"\n'
                '[cycles."1.2.3".history."1.2.3rc4"]\n'
                'status = "prepared"\nkind = "numbered-rc"\n'
                'artifact_version = "1.2.3rc4"\n', encoding="utf-8")
            with mock.patch.dict(select_rc.__globals__, {"CYCLES": channels}):
                self.assertEqual("1.2.3rc4", select_rc(
                    "1.2.3rc4", "1.2.3", recovery=True))
                self.assertEqual("1.2.3rc5", select_rc("1.2.3rc5", "1.2.3"))
                for version, recovery in (("1.2.3rc4", False),
                                          ("1.2.3rc5", True),
                                          ("1.2.3rc3", True)):
                    with self.subTest(version=version, recovery=recovery):
                        with self.assertRaises(script["LocalDeployError"]):
                            select_rc(version, "1.2.3", recovery=recovery)
                original = channels.read_text(encoding="utf-8")
                for before, after in (
                    ('status = "prepared"', 'status = "rejected"'),
                    ('kind = "numbered-rc"', 'kind = "legacy-candidate"'),
                    ('artifact_version = "1.2.3rc4"',
                     'artifact_version = "1.2.3"'),
                ):
                    with self.subTest(replacement=after):
                        channels.write_text(original.replace(before, after),
                                            encoding="utf-8")
                        with self.assertRaises(script["LocalDeployError"]):
                            select_rc("1.2.3rc4", "1.2.3", recovery=True)

    def test_provider_recovery_requires_candidate_confirmed_optional_failure(self):
        script = runpy.run_path(str(REPOSITORY / "tools" / "local-deploy.py"))
        decide = script["_recovery_health"]
        baseline = {"ok": False, "checks": [
            {"check": name, "ok": True, "detail": "healthy"}
            for name in ("installation", "host runtime", "repository registry", "ownership test")
        ] + [{"check": "provider CLI example", "ok": False, "detail": "CLI absent"}]}
        candidate = json.loads(json.dumps(baseline))
        candidate["ok"] = True
        candidate["checks"][-1].update(
            ok=True, detail="on-demand launch not ready; CLI absent")
        self.assertEqual(("provider CLI example",), decide(baseline, candidate))
        for change in ("runtime", "missing", "candidate", "required", "duplicate", "malformed"):
            with self.subTest(change=change):
                old = json.loads(json.dumps(baseline))
                new = json.loads(json.dumps(candidate))
                if change == "runtime":
                    old["checks"][1]["ok"] = False
                elif change == "missing":
                    new["checks"].pop(3)
                elif change == "candidate":
                    new["ok"] = False
                elif change == "required":
                    new["checks"][-1]["detail"] = "launchable executable"
                elif change == "duplicate":
                    new["checks"].append(new["checks"][0])
                else:
                    old["checks"][0]["ok"] = "true"
                with self.assertRaises(script["LocalDeployError"]):
                    decide(old, new)

    def test_candidate_recovery_probe_executes_exact_wheel_without_activation(self):
        script = runpy.run_path(str(REPOSITORY / "tools" / "local-deploy.py"))
        probe = script["_candidate_json"]
        with tempfile.TemporaryDirectory() as temporary:
            wheel = Path(temporary) / "agents_live-1.2.3rc4-py3-none-any.whl"
            with zipfile.ZipFile(wheel, "w") as archive:
                archive.writestr("agents_live/__init__.py", '__version__ = "1.2.3rc4"\n')
                archive.writestr("agents_live/cli/__init__.py", "")
                archive.writestr("agents_live/cli/__main__.py",
                    'import json,sys\nprint(json.dumps({"argv":sys.argv[1:]}))\n')
            with mock.patch.dict(probe.__globals__, {
                "_installed_cli": lambda: Path(sys.executable).parent / "agents-live",
            }):
                self.assertEqual({"argv": ["--json", "doctor", "--all-repos"]},
                                 probe(wheel, "1.2.3rc4", "doctor"))
                with self.assertRaises(script["LocalDeployError"]):
                    probe(wheel, "1.2.3rc5", "doctor")

    def test_provider_recovery_preserves_receipts_refusals_and_rollback(self):
        script = runpy.run_path(str(REPOSITORY / "tools" / "local-deploy.py"))
        deploy_candidate = script["deploy"]
        scope = deploy_candidate.__globals__
        for scenario in (
            "success", "instruction-only", "changed-source", "changed-readme",
            "changed-license", "changed-installer", "changed-changelog",
            "missing-readiness", "unhealthy", "postcheck",
        ):
            with self.subTest(scenario=scenario), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary).resolve()
                wheel = root / "agents_live-1.2.3rc4-py3-none-any.whl"
                wheel.write_bytes(b"retained wheel")
                digest = hashlib.sha256(wheel.read_bytes()).hexdigest()
                (root / "preparation.json").write_text(
                    json.dumps({"commit": "a" * 40}), encoding="utf-8")
                status = {"agents": [{"repository": str(root), "identifier": "sample",
                                      "state": "started", "loadable": True}]}
                old = {"ok": False, "checks": [
                    {"check": name, "ok": True, "detail": "healthy"}
                    for name in ("installation", "host runtime", "repository registry")
                ] + [{"check": "provider CLI example", "ok": False, "detail": "absent"}]}
                new = json.loads(json.dumps(old))
                new["ok"] = True
                new["checks"][-1].update(ok=True, detail="on-demand launch not ready; absent")
                if scenario == "unhealthy":
                    old["checks"][1]["ok"] = False
                selected = ["1.2.2"]
                operations = []
                payload_file = root / "payload"
                payload_file.write_bytes(b"previous payload")
                dashboard = script["Dashboard"](8231, 100, str(root), ())
                dashboard_versions = {8231: "1.2.2"}

                def installed(*arguments):
                    if arguments == ("--json", "doctor", "--all-repos"):
                        return subprocess.CompletedProcess(arguments, 1, json.dumps(old), "")
                    if arguments == ("--repo", str(root), "upgrade", "--skills-only"):
                        self.assertEqual("1.2.2", selected[0])
                        payload_file.write_bytes(b"previous payload")
                        operations.append("refresh")
                        return subprocess.CompletedProcess(arguments, 0, "", "")
                    self.assertEqual(("versions", "activate", "1.2.2"), arguments)
                    self.assertEqual({}, dashboard_versions)
                    operations.append("rollback")
                    selected[0] = "1.2.2"
                    return subprocess.CompletedProcess(arguments, 0, "", "")

                def upgrade_candidate(*_arguments):
                    operations.append("upgrade")
                    selected[0] = "1.2.3rc4"
                    payload_file.write_bytes(b"candidate payload")

                def stop_dashboard(item):
                    operations.append("stop " + dashboard_versions.pop(item.port))

                def restart_dashboards(items):
                    for item in items:
                        dashboard_versions.setdefault(item.port, selected[0])
                    operations.append("dashboards")

                def postcheck(*_arguments):
                    operations.append("postcheck")
                    if scenario == "postcheck":
                        raise script["LocalDeployError"]("postcheck failed")

                with mock.patch.dict(scope, {
                    "_synchronize": lambda: "b" * 40,
                    "_release_configuration": lambda: ("main", "1.2.3"),
                    "_requested_rc": lambda version, _target, **_options: version,
                    "_preparation_directory": lambda _version: root,
                    "_git": lambda *args: "a" * 40 if args[0] == "merge-base" else (
                        {
                            "instruction-only": "AGENTS.md\n.agents/testing.md\n"
                                                ".github/release-cycles.toml\ntools/release-report.py",
                            "changed-source": "src/changed.py",
                            "changed-readme": "README.md",
                            "changed-license": "LICENSE",
                            "changed-installer": "install.sh",
                            "changed-changelog": "src/agents_live/skill/docs/changelog.md",
                        }.get(scenario, "")),
                    "_prepared_artifact": lambda *_args: None if scenario == "missing-readiness" else (wheel, digest),
                    "_require_unchanged_checkout": lambda _commit: None,
                    "_installed_run": installed,
                    "_candidate_json": lambda _wheel, _version, command: new if command == "doctor" else status,
                    "_installed_cli": lambda: root / "current" / "Scripts" / "agents-live.exe",
                    "watchers_on_host": lambda **_kwargs: [],
                    "_running_dashboards": lambda: (dashboard,),
                    "_port_answers": lambda port: port in dashboard_versions,
                    "_stop_dashboard": stop_dashboard,
                    "_restart_dashboards": restart_dashboards,
                    "_upgrade": upgrade_candidate,
                    "_postcheck": postcheck,
                }), mock.patch.dict(scope["RELEASE"], {
                    "_installed_version": lambda: selected[0],
                    "_installed_all_json": lambda _command: status,
                    "_started_watchers": lambda _payload: (),
                }):
                    if scenario in ("success", "instruction-only"):
                        receipt = deploy_candidate(root, rc="1.2.3rc4", recover_provider_readiness=True)
                        payload = json.loads(receipt.read_text(encoding="utf-8"))
                        self.assertTrue(payload["deployed"])
                        self.assertEqual("a" * 40, payload["commit"])
                        self.assertEqual("b" * 40, payload["recovery"]["tool_commit"])
                        self.assertEqual(digest, payload["wheel_sha256"])
                        self.assertEqual("1.2.3rc4", selected[0])
                        self.assertEqual({8231: "1.2.3rc4"}, dashboard_versions)
                    else:
                        with self.assertRaises(script["LocalDeployError"]) as refused:
                            deploy_candidate(root, rc="1.2.3rc4", recover_provider_readiness=True)
                        if scenario.startswith("changed-"):
                            self.assertIn({
                                "changed-source": "src/changed.py",
                                "changed-readme": "README.md",
                                "changed-license": "LICENSE",
                                "changed-installer": "install.sh",
                                "changed-changelog": "src/agents_live/skill/docs/changelog.md",
                            }[scenario], str(refused.exception))
                        self.assertFalse((root / "receipt.json").exists())
                        self.assertEqual("1.2.2", selected[0])
                        self.assertEqual(b"previous payload", payload_file.read_bytes())
                        self.assertEqual({8231: "1.2.2"}, dashboard_versions)
                        if scenario == "postcheck":
                            self.assertIn("rollback", operations)
                            self.assertIn("stop 1.2.3rc4", operations)
                            self.assertIn("refresh", operations)
                            self.assertEqual("dashboards", operations[-1])
                        else:
                            self.assertEqual([], operations)

    def test_local_deploy_stamps_only_the_archived_candidate_source(self) -> None:
        script = runpy.run_path(
            str(REPOSITORY / "tools" / "local-deploy.py"))
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary)
            package = source / "src" / "agents_live"
            skill = package / "skill"
            skill.mkdir(parents=True)
            (source / "pyproject.toml").write_text(
                'version = "6.6.0"\n', encoding="utf-8")
            (package / "__init__.py").write_text(
                '__version__ = "6.6.0"\n', encoding="utf-8")
            (skill / "VERSION").write_text("6.6.0\n", encoding="utf-8")

            script["_stamp_candidate_version"](
                source, "6.6.0", "6.7.0rc1")

            self.assertIn(
                'version = "6.7.0rc1"',
                (source / "pyproject.toml").read_text(encoding="utf-8"))
            self.assertIn(
                '__version__ = "6.7.0rc1"',
                (package / "__init__.py").read_text(encoding="utf-8"))
            self.assertEqual(
                "6.7.0rc1\n",
                (skill / "VERSION").read_text(encoding="utf-8"))
        self.assertEqual((6, 7, 0), script["_version_tuple"](
            "6.7.0.dev0+gabc12345"))

    def test_local_deploy_reuses_only_matching_preparation_evidence(self) -> None:
        script = runpy.run_path(
            str(REPOSITORY / "tools" / "local-deploy.py"))
        prepared = script["_prepared_artifact"]
        scope = prepared.__globals__
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            wheel = root / "candidate.whl"
            wheel.write_bytes(b"wheel")
            receipt = root / "preparation.json"
            payload = {
                "schema": script["LOCAL_PREPARATION_SCHEMA"],
                "prepared": True,
                "commit": "abc123",
                "version": "1.2.3",
                "wheel": str(wheel),
                "wheel_sha256": "digest",
                "platform": sys.platform,
                "os_name": os.name,
                "architecture": script["platform"].machine(),
                "gates": [list(command) for command in script["LOCAL_GATES"]],
                "python": sys.version,
            }
            receipt.write_text(json.dumps(payload), encoding="utf-8")
            with mock.patch.dict(scope, {
                "_state_directory": lambda: root,
            }), mock.patch.dict(scope["RELEASE"], {
                "_sha256": lambda _path: "digest",
            }):
                self.assertEqual(
                    (wheel.resolve(), "digest"),
                    prepared("abc123", "1.2.3"))
                with mock.patch.dict(scope, {"_run": mock.Mock()}) as _scope:
                    self.assertEqual((wheel.resolve(), "digest"),
                                     script["_prepare_artifact"]("abc123", "1.2.3"))
                    scope["_run"].assert_not_called()
                payload["python"] = "different-interpreter"
                receipt.write_text(json.dumps(payload), encoding="utf-8")
                self.assertIsNone(prepared("abc123", "1.2.3"))
                payload["python"] = sys.version
                payload["gates"] = [["stale-gate"]]
                receipt.write_text(json.dumps(payload), encoding="utf-8")
                self.assertIsNone(prepared("abc123", "1.2.3"))
                payload["gates"] = [
                    list(command) for command in script["LOCAL_GATES"]]
                payload["platform"] = "different-platform"
                receipt.write_text(json.dumps(payload), encoding="utf-8")
                self.assertIsNone(prepared("abc123", "1.2.3"))

    def test_local_deploy_worktrees_share_preparation_storage(self) -> None:
        script = runpy.run_path(str(REPOSITORY / "tools" / "local-deploy.py"))
        scope = script["_state_directory"].__globals__
        with tempfile.TemporaryDirectory() as temporary:
            primary = Path(temporary) / "primary"
            sibling = Path(temporary) / "sibling"
            subprocess.run(["git", "init", "-q", str(primary)], check=True)
            subprocess.run(["git", "-C", str(primary), "-c", "user.name=Test",
                            "-c", "user.email=test@example.invalid", "commit",
                            "--allow-empty", "-qm", "fixture"], check=True)
            subprocess.run(["git", "-C", str(primary), "worktree", "add", "--detach",
                            str(sibling)], capture_output=True, check=True)
            destinations = []
            for checkout in (primary, sibling):
                with mock.patch.dict(scope, {"ROOT": checkout}):
                    destinations.append(script["_state_directory"]())
            self.assertEqual(destinations[0], destinations[1])
            self.assertEqual(
                (primary / ".git" / "agents-live-local-deploy").resolve(), destinations[0])

    def test_local_deploy_builds_from_the_recorded_commit(self) -> None:
        script = runpy.run_path(
            str(REPOSITORY / "tools" / "local-deploy.py"))
        prepare = script["_prepare_artifact"]
        scope = prepare.__globals__
        commands: list[list[str]] = []
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            wheel = root / "built" / "agents_live-1.2.3-py3-none-any.whl"
            wheel.parent.mkdir()
            wheel.write_bytes(b"wheel")

            def run(command, **_kwargs):
                commands.append(command)
                if command[:2] == ["git", "archive"]:
                    output = next(
                        item.removeprefix("--output=") for item in command
                        if item.startswith("--output="))
                    Path(output).write_bytes(b"archive")

            with mock.patch.dict(scope, {
                "_prepared_artifact": lambda *_args: None,
                "_state_directory": lambda: root / "state",
                "_stamp_candidate_version": lambda *_args: None,
                "_run": run,
                "_require_unchanged_checkout": mock.Mock(),
            }), mock.patch.object(
                scope["shutil"], "unpack_archive",
                side_effect=lambda _archive, source: Path(source).mkdir(),
            ), mock.patch.object(
                Path, "glob", return_value=iter((wheel,)),
            ), mock.patch.dict(scope["RELEASE"], {
                "_sha256": lambda _path: "digest",
            }):
                artifact, digest = prepare("abc123", "1.2.3")
            self.assertIn("abc123", commands[0])
            self.assertNotIn(str(REPOSITORY), commands[1])
            self.assertEqual("digest", digest)
            self.assertTrue(artifact.is_file())

    def test_local_deploy_rejects_checkout_drift_before_replacement(self) -> None:
        script = runpy.run_path(
            str(REPOSITORY / "tools" / "local-deploy.py"))
        deploy = script["deploy"]
        scope = deploy.__globals__
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            wheel = root / "candidate.whl"
            wheel.write_bytes(b"wheel")
            dashboards = mock.Mock()
            with mock.patch.dict(scope, {
                "_synchronize": lambda: "abc123",
                "_release_configuration": lambda: ("main", "1.2.3"),
                "_requested_rc": lambda version, target, **options: version,
                "_prepare_candidate": lambda *_args: ("abc123", wheel, "digest"),
                "_require_unchanged_checkout": mock.Mock(
                    side_effect=script["LocalDeployError"]("checkout changed")),
                "_running_dashboards": dashboards,
            }), mock.patch.dict(scope["RELEASE"], {
                "_installed_version": lambda: "1.2.3",
            }):
                with self.assertRaisesRegex(
                        script["LocalDeployError"], "checkout changed"):
                    deploy(root, rc="1.2.3rc1")
            dashboards.assert_not_called()

    @contextlib.contextmanager
    def _retained_local_deployment(
        self, changed_path: str = "AGENTS.md", *,
        non_ancestor: bool = False, existing_attempt: bool = True,
    ):
        script = runpy.run_path(str(REPOSITORY / "tools" / "local-deploy.py"))
        scope = script["deploy"].__globals__
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()

            def git(*arguments):
                return subprocess.run(
                    ["git", "-C", str(root), *arguments], check=True,
                    capture_output=True, text=True,
                ).stdout.strip()

            identity = ("-c", "user.name=Test", "-c", "user.email=test@example.invalid")
            git("init", "-q")
            package = root / "src" / "agents_live" / "sample.py"
            package.parent.mkdir(parents=True)
            package.write_text('print("candidate")\n', encoding="utf-8")
            git("add", ".")
            git(*identity, "commit", "-qm", "candidate source")
            source = git("rev-parse", "HEAD")
            if non_ancestor:
                tool = git(*identity, "commit-tree", "HEAD^{tree}", "-m", "unrelated tooling")
            else:
                changed = root / changed_path
                changed.parent.mkdir(parents=True, exist_ok=True)
                changed.write_text("later change\n", encoding="utf-8")
                git("add", ".")
                git(*identity, "commit", "-qm", "later change")
                tool = git("rev-parse", "HEAD")
            if not existing_attempt:
                source = tool
            cycle = root / "cycle"
            attempt = cycle / "1.2.3rc1"
            attempt.mkdir(parents=True)
            if existing_attempt:
                (attempt / "attempt.json").write_text("{}", encoding="utf-8")
            wheel = root / "candidate.whl"
            wheel.write_bytes(b"immutable candidate")
            digest = hashlib.sha256(wheel.read_bytes()).hexdigest()
            preparation = mock.Mock(return_value={
                "wheel": str(wheel), "wheel_sha256": digest,
            })
            prepare = mock.Mock()
            upgrade = mock.Mock()
            unchanged = mock.Mock()
            with mock.patch.dict(scope, {
                "ROOT": root,
                "_synchronize": lambda: tool,
                "_release_configuration": lambda: ("main", "1.2.3"),
                "_requested_rc": lambda version, target, **options: version,
                "_preparation_directory": lambda _version: root / "deployment",
                "_require_unchanged_checkout": unchanged,
                "_installed_cli": lambda: root / "current" / "Scripts" / "agents-live.exe",
                "watchers_on_host": lambda **options: [],
                "_running_dashboards": lambda: (),
                "_restart_dashboards": mock.Mock(),
                "_upgrade": upgrade,
                "_postcheck": mock.Mock(),
            }), mock.patch.dict(scope["RELEASE"], {
                "_installed_version": lambda: "1.2.2",
                "_cycle_directory": lambda _target: cycle,
                "prepare_cycle": prepare,
                "_load_attempt": lambda _version: {"source_commit": source},
                "_retained_preparation": preparation,
                "_installed_all_json": lambda command: (
                    {"ok": True} if command == "doctor" else {"agents": []}),
                "_started_watchers": lambda _status: (),
            }):
                yield root, script, source, tool, prepare, preparation, upgrade, unchanged

    def test_local_deploy_accepts_instruction_only_drift_with_candidate_provenance(self) -> None:
        with self._retained_local_deployment(".agents/testing.md") as fixture:
            root, script, source, tool, prepare, preparation, upgrade, unchanged = fixture
            with contextlib.redirect_stdout(io.StringIO()) as output:
                receipt = script["deploy"](root, rc="1.2.3rc1")
            payload = json.loads(receipt.read_text(encoding="utf-8"))
            self.assertEqual(source, payload["commit"])
            self.assertEqual(tool, payload["tool_commit"])
            self.assertEqual(hashlib.sha256(b"immutable candidate").hexdigest(),
                             payload["wheel_sha256"])
            prepare.assert_not_called()
            preparation.assert_called_once_with({"source_commit": source})
            upgrade.assert_called_once()
            unchanged.assert_called_once_with(tool)
            timings = payload["stage_timings"]
            self.assertEqual("warm", timings["path"])
            self.assertEqual(
                ["source synchronization", "candidate artifact",
                 "baseline status and doctor", "dashboard stop", "runtime upgrade",
                 "dashboard restoration", "post-activation verification"],
                [stage["name"] for stage in timings["stages"]])
            candidate = timings["stages"][1]
            self.assertEqual("reused", candidate["outcome"])
            self.assertIn("package inputs unchanged", candidate["reason"])
            self.assertNotIn("preparation", candidate)
            self.assertTrue(all(stage["outcome"] == "passed"
                                for stage in timings["stages"] if stage is not candidate))
            self.assertIn("Local deployment stages (warm path", output.getvalue())
            self.assertIn("reused", output.getvalue())

    def test_local_deploy_timing_reports_failed_stage_and_rollback(self) -> None:
        with self._retained_local_deployment(".agents/testing.md") as fixture:
            root, script, _source, _tool, _prepare, _preparation, upgrade, _unchanged = fixture
            upgrade.side_effect = script["LocalDeployError"]("upgrade refused")
            with contextlib.redirect_stdout(io.StringIO()) as output, \
                    self.assertRaisesRegex(script["LocalDeployError"], "upgrade refused"):
                script["deploy"](root, rc="1.2.3rc1")
            self.assertFalse((root / "deployment" / "receipt.json").exists())
            summary = output.getvalue()
            self.assertRegex(
                summary, r"failed .*installation: runtime upgrade \(LocalDeployError: upgrade refused\)")
            self.assertRegex(
                summary, r"passed .*service restoration: rollback and dashboard restoration")
            self.assertNotIn("post-activation verification", summary)

    def test_local_deploy_refuses_package_input_drift_without_activation(self) -> None:
        for path in (
            "src/agents_live/sample.py", "src/agents_live/skill/docs/changelog.md",
            "pyproject.toml", "README.md", "LICENSE", ".gitignore",
            "install.ps1", "install.sh",
        ):
            with self.subTest(path=path), self._retained_local_deployment(path) as fixture:
                root, script, _source, _tool, prepare, preparation, upgrade, unchanged = fixture
                with self.assertRaisesRegex(
                        script["LocalDeployError"], "package inputs changed") as refused:
                    script["deploy"](root, rc="1.2.3rc1")
                self.assertIn(path, str(refused.exception))
                prepare.assert_not_called()
                preparation.assert_not_called()
                upgrade.assert_not_called()
                unchanged.assert_not_called()
                self.assertFalse((root / "deployment" / "receipt.json").exists())

    def test_local_deploy_refuses_non_ancestor_without_activation(self) -> None:
        with self._retained_local_deployment(non_ancestor=True) as fixture:
            root, script, _source, _tool, prepare, preparation, upgrade, unchanged = fixture
            with self.assertRaisesRegex(script["LocalDeployError"], "not an ancestor"):
                script["deploy"](root, rc="1.2.3rc1")
            prepare.assert_not_called()
            preparation.assert_not_called()
            upgrade.assert_not_called()
            unchanged.assert_not_called()

    def test_local_deploy_prepares_missing_attempt_from_head(self) -> None:
        with self._retained_local_deployment(existing_attempt=False) as fixture:
            root, script, source, tool, prepare, preparation, upgrade, unchanged = fixture
            prepared = {"schema": 1, "path": "cold", "total_seconds": 1.0, "stages": []}
            preparation.return_value["stage_timings"] = prepared
            with contextlib.redirect_stdout(io.StringIO()):
                receipt = script["deploy"](root, rc="1.2.3rc1")
            payload = json.loads(receipt.read_text(encoding="utf-8"))
            self.assertEqual(source, payload["commit"])
            self.assertEqual(tool, payload["tool_commit"])
            prepare.assert_called_once_with(rc="1.2.3rc1")
            upgrade.assert_called_once()
            unchanged.assert_called_once_with(tool)
            self.assertEqual("cold", payload["stage_timings"]["path"])
            candidate = payload["stage_timings"]["stages"][1]
            self.assertEqual(("candidate artifact", "passed"),
                             (candidate["name"], candidate["outcome"]))
            self.assertEqual(prepared, candidate["preparation"])

    def test_requalified_deploy_rejects_runtime_drift_before_activation(self) -> None:
        script = runpy.run_path(str(REPOSITORY / "tools" / "local-deploy.py"))
        deploy = script["deploy"]
        scope = deploy.__globals__
        source, tool = "a" * 40, "b" * 40
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            preparation = {"wheel": str(root / "candidate.whl"), "wheel_sha256": "digest",
                           "readiness_recovery": {"tool_commit": tool}}
            unchanged = mock.Mock(side_effect=script["LocalDeployError"]("preflight boundary"))
            dashboards = mock.Mock()
            changed = "tools/dashboard-readiness.py"

            def git(*args):
                if args[0] == "merge-base":
                    return source if args[1] == "c" * 40 else args[1]
                return changed

            with mock.patch.dict(scope, {
                "_synchronize": lambda: tool,
                "_release_configuration": lambda: ("main", "1.2.3"),
                "_requested_rc": lambda version, target, **options: version,
                "_git": git,
                "_require_unchanged_checkout": unchanged,
                "_running_dashboards": dashboards,
            }), mock.patch.dict(scope["RELEASE"], {
                "_installed_version": lambda: "1.2.2",
                "_load_attempt": lambda _version: {"source_commit": source},
                "_retained_preparation": lambda _record: preparation,
            }):
                for changed in (
                    "tools/dashboard-readiness.py",
                    "AGENTS.md\n.agents/testing.md\n.agents/development.md\n"
                    ".github/release-cycles.toml\ntools/release-report.py\n"
                    "docs/testing-methodology.md\ntests/test_behaviors.py",
                    "src/agents_live/skill/docs/changelog.md",
                ):
                    with self.subTest(paths=changed), self.assertRaisesRegex(
                            script["LocalDeployError"], "preflight boundary"):
                        deploy(root, rc="1.2.3rc1", requalified=True)
                    unchanged.assert_called_once_with(tool)
                    unchanged.reset_mock()
                for changed in (
                    "src/agents_live/dispatch.py", "install.ps1", "install.sh",
                    "pyproject.toml", "README.md", "LICENSE", ".gitignore",
                    "src/agents_live/skill/docs/commands.md",
                    "AGENTS.md\nsrc/agents_live/dispatch.py\ninstall.sh",
                ):
                    with self.subTest(path=changed):
                        with self.assertRaisesRegex(
                                script["LocalDeployError"], "package inputs changed") as refused:
                            deploy(root, rc="1.2.3rc1", requalified=True)
                        message = str(refused.exception)
                        for path in changed.splitlines():
                            if path != "AGENTS.md":
                                self.assertIn(path, message)
                        self.assertNotIn("AGENTS.md", message)
                changed = "tools/dashboard-readiness.py"
                preparation["readiness_recovery"]["tool_commit"] = "c" * 40
                with self.assertRaisesRegex(script["LocalDeployError"], "reviewed readiness"):
                    deploy(root, rc="1.2.3rc1", requalified=True)
                preparation.pop("readiness_recovery")
                with self.assertRaisesRegex(script["LocalDeployError"], "reviewed readiness"):
                    deploy(root, rc="1.2.3rc1", requalified=True)
                with self.assertRaisesRegex(script["LocalDeployError"], "cannot bypass"):
                    deploy(root, rc="1.2.3rc1", requalified=True, recover_provider_readiness=True)
                unchanged.assert_not_called()
                dashboards.assert_not_called()

    def test_requalified_deploy_rejects_package_file_moved_to_tooling(self) -> None:
        script = runpy.run_path(str(REPOSITORY / "tools" / "local-deploy.py"))
        deploy = script["deploy"]
        scope = deploy.__globals__
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)

            def git(*arguments):
                return subprocess.run(
                    ["git", "-C", str(root), *arguments], check=True,
                    capture_output=True, text=True,
                ).stdout.strip()

            git("init", "-q")
            source_file = root / "src" / "agents_live" / "foo.py"
            source_file.parent.mkdir(parents=True)
            source_file.write_text('print("candidate payload")\n', encoding="utf-8")
            git("add", ".")
            git("-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                "commit", "-qm", "candidate")
            source = git("rev-parse", "HEAD")
            tool_file = root / "tools" / "foo.py"
            tool_file.parent.mkdir()
            source_file.rename(tool_file)
            git("add", "-A")
            git("-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                "commit", "-qm", "move package file to tooling")
            tool = git("rev-parse", "HEAD")
            preparation = mock.Mock(side_effect=AssertionError("input drift bypassed"))
            upgrade = mock.Mock()
            with mock.patch.dict(scope, {
                "ROOT": root,
                "_synchronize": lambda: tool,
                "_release_configuration": lambda: ("main", "1.2.3"),
                "_requested_rc": lambda version, target, **options: version,
                "_upgrade": upgrade,
            }), mock.patch.dict(scope["RELEASE"], {
                "_installed_version": lambda: "1.2.2",
                "_load_attempt": lambda _version: {"source_commit": source},
                "_retained_preparation": preparation,
            }):
                with self.assertRaisesRegex(
                        script["LocalDeployError"], r"src/agents_live/foo\.py"):
                    deploy(root, rc="1.2.3rc1", requalified=True)
            preparation.assert_not_called()
            upgrade.assert_not_called()

    def test_local_deploy_postcheck_uses_release_contract_helpers(self) -> None:
        script = runpy.run_path(
            str(REPOSITORY / "tools" / "local-deploy.py"))
        postcheck = script["_postcheck"]
        scope = postcheck.__globals__
        baseline = (("C:/repo", "sample-123", "started", True),)
        status = {"ok": True, "agents": []}
        contract = mock.Mock(return_value=baseline)
        watcher_contract = mock.Mock(return_value=(
            ("C:/repo", "sample-123"),))
        all_results = {
            "status": status,
            "doctor": {"ok": True},
        }
        with mock.patch.dict(scope, {
            "_direct_url": lambda: Path("wheel.whl"),
        }), mock.patch.dict(scope["RELEASE"], {
            "_installed_all_json": lambda command: all_results[command],
            "_installed_version": lambda: "1.2.3",
            "_status_contract": contract,
            "_status_rows": lambda _payload: [],
            "_started_watchers": watcher_contract,
        }):
            postcheck(
                Path("wheel.whl"), "1.2.3", baseline,
                (("C:/repo", "sample-123"),), ())
        contract.assert_called_once_with(status)
        watcher_contract.assert_called_once_with({"agents": []})

    def test_local_deploy_counts_launcher_and_child_as_one_watcher(self) -> None:
        script = runpy.run_path(
            str(REPOSITORY / "tools" / "local-deploy.py"))
        repository = str(Path("C:/repo").resolve())

        logical = script["_logical_watchers"]([
            (101, "sample-123", "C:/repo"),
            (102, "sample-123", "C:/repo"),
            (103, "other-456", "C:/repo"),
        ])

        self.assertEqual((
            (repository, "other-456"),
            (repository, "sample-123"),
        ), logical)
        self.assertLessEqual(set(logical), {
            (repository, "other-456"),
            (repository, "sample-123"),
        })

    def test_local_deploy_waits_through_transient_empty_dashboard_rows(
            self) -> None:
        script = runpy.run_path(
            str(REPOSITORY / "tools" / "local-deploy.py"))
        wait = script["_await_api_rows"]
        scope = wait.__globals__
        responses = iter((None, {"agents": []}, {"agents": [{"name": "ok"}]}))
        with mock.patch.dict(scope, {
            "_api": lambda _port, **_kwargs: next(responses),
        }), mock.patch.object(scope["time"], "sleep", return_value=None):
            self.assertEqual(
                [{"name": "ok"}], wait(8231, timeout_s=10)["agents"])

    def test_local_deploy_accepts_slow_healthy_dashboard_response(self) -> None:
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        from threading import Thread

        script = runpy.run_path(str(REPOSITORY / "tools" / "local-deploy.py"))

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                time.sleep(2.2)
                self.send_response(200)
                self.end_headers()
                with contextlib.suppress(OSError):
                    self.wfile.write(b'{"agents": [{"name": "healthy"}]}')

            def log_message(self, *_args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            self.assertEqual(
                [{"name": "healthy"}], script["_await_api_rows"](
                    server.server_port, timeout_s=3)["agents"])
        finally:
            server.shutdown()
            server.server_close()
            worker.join()

    def test_candidate_acceptance_waits_for_slow_dashboard_within_deadline(
            self) -> None:
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        script = runpy.run_path(
            str(REPOSITORY / "tools" / "candidate-operational.py"))
        wait = script["_await_api"]

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                threading.Event().wait(2.2)
                with contextlib.suppress(OSError):
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(b'{"agents": [{"name": "healthy"}]}')

            def log_message(self, *_args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        process = mock.Mock(poll=mock.Mock(return_value=None))
        try:
            with mock.patch.dict(wait.__globals__, {"READY_TIMEOUT_S": 4}):
                self.assertEqual(
                    [{"name": "healthy"}],
                    wait(process, server.server_port)["agents"])
            with mock.patch.dict(wait.__globals__, {"READY_TIMEOUT_S": 0.2}):
                started = time.monotonic()
                with self.assertRaisesRegex(
                        script["OperationalError"], "did not serve agent rows"):
                    wait(process, server.server_port)
                self.assertLess(time.monotonic() - started, 2)
        finally:
            server.shutdown()
            server.server_close()
            worker.join()

    def test_local_deploy_cleans_the_dashboard_tree_after_readiness_failure(
            self) -> None:
        script = runpy.run_path(
            str(REPOSITORY / "tools" / "local-deploy.py"))
        start = script["_start_dashboard"]
        scope = start.__globals__
        process = mock.Mock()
        process.poll.return_value = None
        cleanup = mock.Mock()
        dashboard = script["Dashboard"](8231, 100, "C:/repo", ())
        with mock.patch.dict(scope, {
            "_installed_cli": lambda: Path("agents-live"),
            "_await_api_rows": mock.Mock(
                side_effect=script["LocalDeployError"]("not ready")),
            "_terminate_dashboard_tree": cleanup,
            "READY_TIMEOUT_S": 0,
        }), mock.patch.object(
            scope["subprocess"], "Popen", return_value=process,
        ):
            with self.assertRaisesRegex(
                    script["LocalDeployError"], "did not serve"):
                start(dashboard)
        cleanup.assert_called_once_with(process, 8231)

    def test_local_deploy_uses_native_hidden_spawn_policy(self) -> None:
        script = runpy.run_path(str(REPOSITORY / "tools" / "local-deploy.py"))
        start = script["_start_dashboard"]
        scope = start.__globals__
        process = mock.Mock()
        process.poll.return_value = None
        dashboard = script["Dashboard"](8231, 100, "C:/repo", ())
        with mock.patch.dict(scope, {
            "_installed_cli": lambda: Path("agents-live"),
            "_await_api_rows": mock.Mock(return_value={"agents": [{"name": "ok"}]}),
        }), mock.patch.object(scope["hostruntime"], "spawn_detached",
                              return_value=process) as spawn:
            start(dashboard)
        spawn.assert_called_once_with(
            ["agents-live", "--repo", "C:/repo", "dashboard", "--port", "8231"],
            cwd="C:/repo", stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def test_local_deploy_cleans_interrupted_startup(self) -> None:
        script = runpy.run_path(str(REPOSITORY / "tools" / "local-deploy.py"))
        start = script["_start_dashboard"]
        scope = start.__globals__
        process = mock.Mock()
        process.poll.return_value = None
        cleanup = mock.Mock()
        with mock.patch.dict(scope, {
            "_installed_cli": lambda: Path("agents-live"),
            "_await_api_rows": mock.Mock(side_effect=KeyboardInterrupt),
            "_terminate_dashboard_tree": cleanup,
        }), mock.patch.object(scope["hostruntime"], "spawn_detached", return_value=process):
            with self.assertRaises(KeyboardInterrupt):
                start(script["Dashboard"](8231, 100, "C:/repo", ()))
        cleanup.assert_called_once_with(process, 8231)

    def test_local_deploy_waits_for_launcher_after_managed_stop(self) -> None:
        script = runpy.run_path(str(REPOSITORY / "tools" / "local-deploy.py"))
        terminate = script["_terminate_dashboard_tree"]
        process = mock.Mock()
        with mock.patch.dict(terminate.__globals__, {
            "_installed_run": mock.Mock(return_value=subprocess.CompletedProcess([], 0)),
            "_await_port_closed": mock.Mock(),
        }):
            terminate(process, 8231)
        process.wait.assert_called_once_with(timeout=10)

    def test_local_deploy_attempts_every_dashboard_restart(self) -> None:
        script = runpy.run_path(
            str(REPOSITORY / "tools" / "local-deploy.py"))
        restart = script["_restart_dashboards"]
        scope = restart.__globals__
        first = script["Dashboard"](8231, 100, "C:/one", ())
        second = script["Dashboard"](8232, 200, "C:/two", ())
        attempted = []

        def start(dashboard):
            attempted.append(dashboard.port)
            if dashboard == first:
                raise script["LocalDeployError"]("first failed")

        with mock.patch.dict(scope, {
            "_port_answers": lambda _port: False,
            "_start_dashboard": start,
        }):
            with self.assertRaisesRegex(
                    script["LocalDeployError"], "8231.*first failed"):
                restart((first, second))
        self.assertEqual([8231, 8232], attempted)

    def test_local_deploy_rejects_wheel_mutation_around_upgrade(self) -> None:
        script = runpy.run_path(
            str(REPOSITORY / "tools" / "local-deploy.py"))
        upgrade = script["_upgrade"]
        scope = upgrade.__globals__
        digests = iter(("digest", "changed"))
        upgrade_once = mock.Mock(return_value=None)
        with mock.patch.dict(scope["RELEASE"], {
            "_sha256": lambda _wheel: next(digests),
        }), mock.patch.dict(scope, {
            "_upgrade_once": upgrade_once,
        }):
            with self.assertRaisesRegex(
                    script["LocalDeployError"], "changed during replacement"):
                upgrade(Path("C:/repo"), Path("wheel.whl"), "digest")
        upgrade_once.assert_called_once_with(
            Path("C:/repo"), Path("wheel.whl"))

    def test_local_deploy_accepts_synchronous_self_managed_windows_upgrade(
            self) -> None:
        """Generation switching does not need the uv replacement helper."""
        script = runpy.run_path(
            str(REPOSITORY / "tools" / "local-deploy.py"))
        upgrade_once = script["_upgrade_once"]
        scope = upgrade_once.__globals__
        windows = mock.Mock()
        windows.name = "nt"
        completed = subprocess.CompletedProcess(
            [], 0, "Activated self-managed generation 6.7.0\n", "")
        installed_run = mock.Mock(return_value=completed)
        with mock.patch.dict(scope, {
            "os": windows,
            "_installed_cli": lambda: Path("generation/agents-live.exe"),
            "_installed_run": installed_run,
        }):
            self.assertIsNone(
                upgrade_once(Path("C:/repo"), Path("candidate.whl")))
        installed_run.assert_called_once_with(
            "--repo", str(Path("C:/repo")), "upgrade", "--from",
            str(Path("candidate.whl")))

    def test_operational_preflight_checks_browser_dashboard_and_agents(
            self) -> None:
        script = runpy.run_path(
            str(REPOSITORY / "tools" / "candidate-operational.py"))
        preflight = script["_preflight"]
        scope = preflight.__globals__
        browser = mock.Mock()
        playwright = mock.Mock()
        playwright.chromium.launch.return_value = browser
        manager = mock.MagicMock()
        manager.__enter__.return_value = playwright
        sync_api = mock.Mock(sync_playwright=mock.Mock(return_value=manager))
        status = {"ok": True, "agents": [
            {
                "identifier": "sample-123", "loadable": True,
                "state": "started", "execution": {"watch": "src/**"},
                "is_owner": True, "ownership_available": True,
            },
            {"identifier": "cost-agent-456", "loadable": True},
        ]}
        with (
            mock.patch.dict(sys.modules, {"playwright.sync_api": sync_api}),
            mock.patch.dict(scope, {
                "_run": mock.Mock(return_value=mock.Mock(
                    stdout="No dashboard started by this host is running.")),
                "_json": mock.Mock(return_value=status),
                "_browser_executable": lambda: Path("browser.exe"),
                "_resident_watcher_ids": lambda _repo: {"sample-123"},
            }),
        ):
            preflight(
                Path("agents-live.exe"), Path("C:/repo"),
                "sample-123", "cost-agent-456")
            with self.assertRaisesRegex(
                    script["OperationalError"], "must be distinct"):
                preflight(
                    Path("agents-live.exe"), Path("C:/repo"),
                    "sample-123", "sample-123")
        playwright.chromium.launch.assert_called_once_with(
            executable_path=str(Path("browser.exe")), headless=True)
        browser.close.assert_called_once_with()

    def test_operational_preflight_rejects_intent_only_watchers(self) -> None:
        script = runpy.run_path(
            str(REPOSITORY / "tools" / "candidate-operational.py"))
        preflight = script["_preflight"]
        scope = preflight.__globals__
        status = {"ok": True, "agents": [
            {
                "identifier": "watcher-123", "loadable": True,
                "state": "started", "execution": {"watch": "src/**"},
                "is_owner": True, "ownership_available": True,
            },
            {"identifier": "cost-agent-456", "loadable": True},
        ]}
        manager = mock.MagicMock()
        manager.__enter__.return_value = mock.Mock()
        sync_api = mock.Mock(
            sync_playwright=mock.Mock(return_value=manager))
        with mock.patch.dict(
                sys.modules, {"playwright.sync_api": sync_api}), \
                mock.patch.dict(scope, {
                    "_run": mock.Mock(return_value=mock.Mock(
                        stdout="No dashboard started by this host is running.")),
                    "_json": mock.Mock(return_value=status),
                    "_resident_watcher_ids": lambda _repo: set(),
                    "_browser_executable": lambda: Path("browser.exe"),
                }):
            with self.assertRaisesRegex(
                    script["OperationalError"],
                    "started watcher processes are not resident.*watcher-123"):
                preflight(
                    Path("agents-live.exe"), Path("C:/repo"),
                    "watcher-123", "cost-agent-456")

    def test_operational_preflight_ignores_remote_started_watchers(self) -> None:
        script = runpy.run_path(
            str(REPOSITORY / "tools" / "candidate-operational.py"))
        preflight = script["_preflight"]
        scope = preflight.__globals__
        browser = mock.Mock()
        playwright = mock.Mock()
        playwright.chromium.launch.return_value = browser
        manager = mock.MagicMock()
        manager.__enter__.return_value = playwright
        sync_api = mock.Mock(sync_playwright=mock.Mock(return_value=manager))
        status = {"ok": True, "agents": [
            {
                "identifier": "remote-watcher-123", "loadable": True,
                "state": "started", "execution": {"watch": "src/**"},
                "is_owner": False, "ownership_available": True,
            },
            {"identifier": "sample-123", "loadable": True},
            {"identifier": "cost-agent-456", "loadable": True},
        ]}
        with (
            mock.patch.dict(sys.modules, {"playwright.sync_api": sync_api}),
            mock.patch.dict(scope, {
                "_run": mock.Mock(return_value=mock.Mock(
                    stdout="No dashboard started by this host is running.")),
                "_json": mock.Mock(return_value=status),
                "_browser_executable": lambda: Path("browser.exe"),
                "_resident_watcher_ids": lambda _repo: set(),
            }),
        ):
            preflight(
                Path("agents-live.exe"), Path("C:/repo"),
                "sample-123", "cost-agent-456")
        browser.close.assert_called_once_with()

    def test_windows_process_query_uses_a_real_tab_delimiter(self) -> None:
        script = runpy.run_path(
            str(REPOSITORY / "tools" / "candidate-operational.py"))
        scope = script["_process_command_lines"].__globals__
        windows = mock.Mock()
        windows.name = "nt"
        completed = mock.Mock(
            returncode=0,
            stdout="42\tC:\\tools\\agents-live.exe watch-loop sample-123\n",
        )
        run = mock.Mock(return_value=completed)
        with mock.patch.dict(scope, {
            "os": windows,
            "subprocess": mock.Mock(run=run, TimeoutExpired=subprocess.TimeoutExpired),
        }), mock.patch.object(scope["shutil"], "which", return_value="powershell"):
            self.assertEqual(
                ("C:\\tools\\agents-live.exe watch-loop sample-123",),
                script["_process_command_lines"]())
        command = run.call_args.args[0][-1]
        self.assertIn("[char]9", command)
        self.assertNotIn("`t", command)

    def test_resident_watcher_matching_uses_the_exact_quoted_repository(self) -> None:
        script = runpy.run_path(
            str(REPOSITORY / "tools" / "candidate-operational.py"))
        resident = script["_resident_watcher_ids"]
        scope = resident.__globals__
        with tempfile.TemporaryDirectory() as temporary:
            parent = Path(temporary)
            repository = parent / "repo with space"
            other = parent / "repo with space-copy"
            repository.mkdir()
            other.mkdir()
            commands = (
                f'agents-live --repo "{repository}" status',
                f'not-agents-live --repo "{repository}" diagnostic watch-loop '
                'fake-123 --runtime-role watcher',
                f'agents-live --repo "{other}" internal watch-loop sample-123 '
                '--runtime-role watcher',
                f'agents-live --repo "{repository}" internal watch-loop sample-123 '
                '--runtime-role watcher',
            )
            with mock.patch.dict(scope, {
                "_process_command_lines": lambda: commands,
            }):
                self.assertEqual({"sample-123"}, resident(repository))
                self.assertEqual(set(), resident(parent / "repo"))

    def test_resident_watcher_matching_reads_the_v2_metadata_target(self) -> None:
        script = runpy.run_path(
            str(REPOSITORY / "tools" / "candidate-operational.py"))
        resident = script["_resident_watcher_ids"]
        scope = resident.__globals__
        with tempfile.TemporaryDirectory() as temporary:
            repository = Path(temporary).resolve()
            metadata = artifacts.encode(artifacts.InvocationMetadata(
                "0123456789abcdef01234567",
                f"repo:{repository}",
                "agent:sample-123",
            ))
            command = (
                f'agents-live --repo "{repository}" internal watch-loop '
                f'--metadata {metadata} sample-123'
            )
            with mock.patch.dict(scope, {
                "_process_command_lines": lambda: (command,),
            }):
                self.assertEqual({"sample-123"}, resident(repository))

    def test_posix_process_query_preserves_nul_delimited_argv(self) -> None:
        script = runpy.run_path(
            str(REPOSITORY / "tools" / "candidate-operational.py"))
        argv = [
            "agents-live", "--repo", "/tmp/repo with space",
            "internal", "watch-loop", "sample-123",
            "--runtime-role", "watcher",
        ]
        rendered = script["_decode_posix_command_line"](
            b"\0".join(item.encode() for item in argv) + b"\0")
        self.assertEqual(argv, shlex.split(rendered))

    def test_operational_cost_probe_requires_positive_list_cost(self) -> None:
        script = runpy.run_path(
            str(REPOSITORY / "tools" / "candidate-operational.py"))
        verify = script["_verify_cost_capture"]
        scope = verify.__globals__
        run = {"ok": True, "status": "success", "run_id": "abc123"}
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            (root / "Agents").mkdir()
            homes = {
                name: str(root / directory)
                for name, directory in _ISOLATED_HOMES.items()
            }
            environment = {
                **os.environ,
                **homes,
                "AGENTS_LIVE_REPO": str(root),
            }
            with mock.patch.dict(os.environ, environment):
                directory = paths.repo_state_dir(root) / "logs"
                directory.mkdir(parents=True, exist_ok=True)
                log = directory / "cost-agent-456.jsonl"
                obs.record(log, obs.create(
                    "done", "ok", repository=str(root),
                    agent="cost-agent-456", run_id="abc123",
                    origin="manual", usage=(
                        ("ai_credits", "25"),
                        ("list_cost_usd", "0.25"),
                    )))
                append_event(log, (json.dumps({
                    "spec": 1,
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                    "event": "run",
                    "status": "success",
                    "repository": str(root),
                    "agent": "cost-agent-456",
                    "run_id": "other-run",
                    "origin": "manual",
                    "usage": ['["ai_credits","1"]'],
                }) + "\n").encode("utf-8"))
                archive = directory / "archive"
                archive.mkdir()
                writer = qlog.duckdb.connect(":memory:")
                writer.sql(
                    "CREATE TABLE archived AS SELECT "
                    "TIMESTAMPTZ '2026-08-16T00:00:00Z' AS ts, "
                    "'other-agent'::VARCHAR AS agent_name, "
                    "'done'::VARCHAR AS phase, 'ok'::VARCHAR AS status, "
                    "'manual'::VARCHAR AS trigger, 1::INTEGER AS log_schema, "
                    "'other-run'::VARCHAR AS run_id, "
                    "['[\"ai_credits\",\"1\"]']::VARCHAR[] AS usage"
                )
                writer.sql(
                    f"COPY archived TO '{archive / '2026-08.parquet'}' "
                    "(FORMAT PARQUET)"
                )
            completed = subprocess.run(
                [
                    sys.executable, "-m", "agents_live.cli", "--json",
                    "--repo", str(root), "logs", "--all", "--sql",
                    "select * from log where run_id = 'abc123' limit 20",
                ],
                cwd=root,
                env=environment,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
            )
            self.assertEqual(0, completed.returncode, completed.stderr)
            positive = json.loads(completed.stdout)
            self.assertEqual([
                ["ai_credits", "25"],
                ["list_cost_usd", "0.25"],
            ], positive["records"][0]["usage"])
            positive["records"][0]["usage"].insert(0, "{malformed")
            with mock.patch.dict(scope, {
                "_json": mock.Mock(side_effect=(run, positive)),
            }):
                self.assertEqual(
                    ("abc123", 0.25),
                    verify(
                        Path("agents-live"), root,
                        "cost-agent-456"))
        numeric = {"ok": True, "records": [{
            "agent_name": "cost-agent-456", "run_id": "abc123",
            "status": "ok", "usage": [["list_cost_usd", 0.5]],
        }]}
        with mock.patch.dict(scope, {
            "_json": mock.Mock(side_effect=(run, numeric)),
        }):
            self.assertEqual(
                ("abc123", 0.5),
                verify(
                    Path("agents-live"), Path("C:/repo"),
                    "cost-agent-456"))
        missing = {"ok": True, "records": [{
            "agent_name": "cost-agent-456", "run_id": "abc123",
            "status": "ok", "usage": [],
        }]}
        with mock.patch.dict(scope, {
            "_json": mock.Mock(side_effect=(run, missing)),
        }):
            with self.assertRaisesRegex(
                    script["OperationalError"], "no positive list_cost_usd"):
                verify(Path("agents-live"), Path("C:/repo"), "cost-agent-456")
        for invalid in (
            "true", "0", "-0.1", '"NaN"', '"Infinity"', '"-Infinity"',
        ):
            invalid_cost = {"ok": True, "records": [{
                "agent_name": "cost-agent-456", "run_id": "abc123",
                "status": "ok",
                "usage": [f'["list_cost_usd",{invalid}]'],
            }]}
            with mock.patch.dict(scope, {
                "_json": mock.Mock(side_effect=(run, invalid_cost)),
            }):
                with self.assertRaisesRegex(
                        script["OperationalError"],
                        "no positive list_cost_usd"):
                    verify(
                        Path("agents-live"), Path("C:/repo"),
                        "cost-agent-456")

    def test_operational_dashboard_cost_includes_accepted_run(self) -> None:
        script = runpy.run_path(
            str(REPOSITORY / "tools" / "candidate-operational.py"))
        verify = script["_verify_dashboard_cost"]
        before = {"agents": [{
            "identifier": "cost-agent-456",
            "cost_day_value": 10.0,
            "cost_week_value": 20.0,
        }]}
        unchanged = {"agents": [dict(before["agents"][0])]}
        with self.assertRaisesRegex(
                script["OperationalError"],
            "did not equal accepted run cost"):
            verify(
                before, unchanged, "cost-agent-456", 0.25)
        after = {"agents": [{
            "identifier": "cost-agent-456",
            "cost_day_value": 10.25,
            "cost_week_value": 20.25,
        }]}
        verify(before, after, "cost-agent-456", 0.25)
        for daily, weekly in ((10.25, 20.0), (10.0, 20.25)):
            with self.subTest(daily=daily, weekly=weekly):
                one_sided = {"agents": [{
                    "identifier": "cost-agent-456",
                    "cost_day_value": daily,
                    "cost_week_value": weekly,
                }]}
                with self.assertRaisesRegex(
                        script["OperationalError"],
                        "did not equal accepted run cost"):
                    verify(before, one_sided, "cost-agent-456", 0.25)

    def test_operational_cost_attribution_rejects_intervening_run(self) -> None:
        script = runpy.run_path(
            str(REPOSITORY / "tools" / "candidate-operational.py"))
        verify = script["_verify_cost_attribution"]
        scope = verify.__globals__
        concurrent = {"ok": True, "records": [
            {"run_id": "abc123"},
            {"run_id": "other456"},
        ]}
        with mock.patch.dict(scope, {
            "_json": mock.Mock(return_value=concurrent),
        }):
            with self.assertRaisesRegex(
                    script["OperationalError"],
                    "expected only abc123"):
                verify(
                    Path("agents-live"), Path("C:/repo"),
                    "cost-agent-456", "abc123",
                    "2026-01-01T00:00:00+00:00")

    def test_operational_runner_restores_baseline_after_dashboard_failure(
            self) -> None:
        script = runpy.run_path(
            str(REPOSITORY / "tools" / "candidate-operational.py"))
        main = script["main"]
        scope = main.__globals__
        row = {
            "identifier": "sample-123",
            "name": "sample",
            "state": "started",
            "loadable": True,
        }
        transitions: list[bool] = []

        def payload(_cli, _repo, command, *_args):
            if command == "status":
                return {"ok": True, "agents": [row]}
            if command == "logs":
                return {"ok": True, "records": [{
                    "agent_name": "sample-123", "phase": "done",
                    "status": "ok", "run_id": "abc123"}]}
            if command == "run":
                return {"ok": True, "status": "success", "run_id": "abc123"}
            return {"ok": True}

        with (
            mock.patch.object(
                sys, "argv", [
                    "candidate-operational.py",
                    "--cli", str(REPOSITORY / "agents-live"),
                    "--repo", str(REPOSITORY),
                    "--agent", "sample-123",
                    "--cost-agent", "cost-agent-456",
                ]),
            mock.patch.dict(scope, {
                "_json": payload,
                "_run": lambda *_args, **_kwargs: mock.Mock(
                    stdout="sample-123 timeline"),
                "_set_started": lambda _cli, _repo, _agent, started: (
                    transitions.append(started)),
                "_dashboard_actions": mock.Mock(
                    side_effect=script["OperationalError"]("dashboard failed")),
                "_verify_cost_capture": mock.Mock(),
            }),
        ):
            with self.assertRaisesRegex(
                    script["OperationalError"], "dashboard failed"):
                main()
        self.assertEqual([False, True, True], transitions)

    def test_operational_runner_restores_baseline_after_interrupt(self) -> None:
        script = runpy.run_path(
            str(REPOSITORY / "tools" / "candidate-operational.py"))
        main = script["main"]
        scope = main.__globals__
        row = {
            "identifier": "sample-123",
            "name": "sample",
            "state": "started",
            "loadable": True,
        }
        transitions: list[bool] = []

        def payload(_cli, _repo, command, *_args):
            if command == "status":
                return {"ok": True, "agents": [row]}
            if command == "logs":
                return {"ok": True, "records": [{
                    "agent_name": "sample-123", "phase": "done",
                    "status": "ok", "run_id": "abc123"}]}
            if command == "run":
                return {"ok": True, "status": "success", "run_id": "abc123"}
            return {"ok": True}

        with (
            mock.patch.object(
                sys, "argv", [
                    "candidate-operational.py",
                    "--cli", str(REPOSITORY / "agents-live"),
                    "--repo", str(REPOSITORY),
                    "--agent", "sample-123",
                    "--cost-agent", "cost-agent-456",
                ]),
            mock.patch.dict(scope, {
                "_json": payload,
                "_run": lambda *_args, **_kwargs: mock.Mock(
                    stdout="sample-123 timeline"),
                "_set_started": lambda _cli, _repo, _agent, started: (
                    transitions.append(started)),
                "_dashboard_actions": mock.Mock(
                    side_effect=KeyboardInterrupt()),
                "_verify_cost_capture": mock.Mock(),
            }),
        ):
            with self.assertRaises(KeyboardInterrupt):
                main()
        self.assertEqual([False, True, True], transitions)

    def test_operational_runner_rejects_skipped_run_with_fresh_other_record(
            self) -> None:
        script = runpy.run_path(
            str(REPOSITORY / "tools" / "candidate-operational.py"))
        main = script["main"]
        scope = main.__globals__
        row = {
            "identifier": "sample-123", "name": "sample",
            "state": "started", "loadable": True,
        }

        def payload(_cli, _repo, command, *_args):
            if command == "status":
                return {"ok": True, "agents": [row]}
            if command == "logs":
                return {"ok": True, "records": [{
                    "agent_name": "sample-123", "phase": "done", "status": "ok",
                    "run_id": "concurrent456"}]}
            if command == "run":
                return {"ok": True, "status": "skipped",
                        "run_id": "skipped123", "message": "already-running"}
            return {"ok": True}

        with (
            mock.patch.object(
                sys, "argv", [
                    "candidate-operational.py", "--cli", "agents-live",
                    "--repo", str(REPOSITORY), "--agent", "sample-123",
                    "--cost-agent", "cost-agent-456",
                ]),
            mock.patch.dict(scope, {
                "_json": payload,
                "_run": lambda *_args, **_kwargs: mock.Mock(stdout=""),
                "_set_started": mock.Mock(),
                "_dashboard_actions": mock.Mock(),
                "_verify_cost_capture": mock.Mock(),
            }),
        ):
            with self.assertRaisesRegex(
                    script["OperationalError"], "explicit run.*was skipped"):
                main()

    def test_operational_dashboard_run_requires_successful_terminal_event(
            self) -> None:
        script = runpy.run_path(
            str(REPOSITORY / "tools" / "candidate-operational.py"))
        await_run = script["_await_dashboard_run"]
        scope = await_run.__globals__
        skipped = {"ok": True, "records": [{
            "agent_name": "sample-123",
            "run_id": "abc123",
            "status": "error",
        }]}
        with mock.patch.dict(scope, {
            "_json": mock.Mock(return_value=skipped),
        }):
            with self.assertRaisesRegex(
                    script["OperationalError"],
                    "dashboard Run was not successful"):
                await_run(
                    Path("agents-live"), Path("C:/repo"),
                    "sample-123", "2026-01-01T00:00:00+00:00")

        action = {"ok": True, "records": [{
            "agent_name": "sample-123",
            "run_id": "abc123",
            "status": "ok",
        }]}
        terminal = {"ok": True, "records": [{
            "agent_name": "sample-123",
            "run_id": "abc123",
            "phase": "done",
            "status": "ok",
        }]}
        with mock.patch.dict(scope, {
            "_json": mock.Mock(side_effect=(action, terminal)),
        }):
            self.assertEqual(
                "abc123",
                await_run(
                    Path("agents-live"), Path("C:/repo"),
                    "sample-123", "2026-01-01T00:00:00+00:00"))

    def test_dashboard_process_cleanup_runs_after_browser_close_error(self) -> None:
        script = runpy.run_path(
            str(REPOSITORY / "tools" / "candidate-operational.py"))
        dashboard_actions = script["_dashboard_actions"]
        scope = dashboard_actions.__globals__
        process = mock.Mock()
        process.pid = 42
        process.poll.return_value = None
        browser = mock.Mock()
        browser.close.side_effect = RuntimeError("browser close failed")
        playwright = mock.Mock()
        playwright.chromium.launch.return_value = browser
        manager = mock.MagicMock()
        manager.__enter__.return_value = playwright
        manager.__exit__.return_value = False
        sync_api = mock.Mock(sync_playwright=mock.Mock(return_value=manager))
        terminated: list[list[str]] = []
        dashboard_lists = iter((
            "No dashboard started by this host is running.",
            "PORT PID\n8232 42",
            "No dashboard started by this host is running.",
        ))
        with (
            mock.patch.dict(sys.modules, {"playwright.sync_api": sync_api}),
            mock.patch.dict(scope, {
                "_free_port": lambda: 8232,
                "_await_api": lambda *_args, **kwargs: (
                    kwargs.get("observe", lambda: None)()
                    or {"agents": [{
                        "identifier": "cost-agent-456",
                        "cost_day_value": 0.25,
                        "cost_week_value": 0.25,
                    }]}),
                "_registered_dashboard_pid": lambda *_args: 42,
                "_api": lambda _port: {"agents": [{
                    "identifier": "cost-agent-456",
                    "cost_day_value": 0.25,
                    "cost_week_value": 0.25,
                }]},
                "_verify_cost_capture": lambda *_args: ("abc123", 0.25),
                "_await_dashboard_cost": lambda *_args: None,
                "_verify_cost_attribution": lambda *_args: None,
                "_run": lambda *_args, **_kwargs: mock.Mock(
                    stdout=next(dashboard_lists)),
                "_port_answers": lambda _port: False,
                "_browser_executable": lambda: Path("browser.exe"),
                "subprocess": mock.Mock(
                    Popen=mock.Mock(return_value=process),
                    run=mock.Mock(side_effect=lambda command, **_kwargs: (
                        terminated.append(command) or mock.Mock(returncode=0)))),
                "os": mock.Mock(name="nt"),
            }),
        ):
            scope["os"].name = "nt"
            with self.assertRaisesRegex(RuntimeError, "browser close failed"):
                dashboard_actions(
                    Path("agents-live.exe"), Path("C:/repo"),
                    "sample-123", "sample", True,
                    "cost-agent-456")
        self.assertIn([
            "agents-live.exe", "--repo", str(Path("C:/repo")),
            "dashboard", "stop", "--port", "8232",
        ], terminated)
        self.assertNotIn(["taskkill", "/T", "/F", "/PID", "42"], terminated)

    def test_dashboard_stop_requires_browser_visible_stopped_state(self) -> None:
        script = runpy.run_path(
            str(REPOSITORY / "tools" / "candidate-operational.py"))
        dashboard_actions = script["_dashboard_actions"]
        scope = dashboard_actions.__globals__
        cost_probe = mock.Mock(return_value=("abc123", 0.25))
        for baseline in (True, False):
            with self.subTest(baseline=baseline):
                process = mock.Mock(pid=42)
                process.poll.return_value = None
                process.wait.return_value = 0
                start_button = mock.Mock()
                start_button.wait_for.side_effect = RuntimeError(
                    "start control never appeared")
                action_order: list[str] = []
                run_button = mock.Mock()
                run_button.click.side_effect = lambda: action_order.append("run")
                row = mock.Mock()

                def row_button(_role, *, name):
                    if name == "Register this host's cron/watcher":
                        return start_button
                    if name == "Run this agent once now":
                        return run_button
                    return mock.Mock()

                row.get_by_role.side_effect = row_button
                row.count.return_value = 1
                page = mock.Mock()
                page.get_by_role.return_value.filter.return_value = row
                refresh_lines = mock.Mock()
                refresh_lines.count.return_value = 1
                refresh_lines.nth.return_value.wait_for.side_effect = (
                    lambda **_kwargs: action_order.append("health-ready"))

                def page_text(value, **_kwargs):
                    rendered = (
                        "[14:00:00 MDT] "
                        "Health check dashboard refresh complete"
                    )
                    if isinstance(value, re.Pattern) and value.search(rendered):
                        return refresh_lines
                    return mock.Mock()

                page.get_by_text.side_effect = page_text
                browser = mock.Mock()
                browser.new_page.return_value = page
                playwright = mock.Mock()
                playwright.chromium.launch.return_value = browser
                manager = mock.MagicMock()
                manager.__enter__.return_value = playwright
                sync_api = mock.Mock(
                    sync_playwright=mock.Mock(return_value=manager))
                dashboard_lists = iter((
                    "No dashboard started by this host is running.",
                    "PORT PID\n8232 42",
                    "No dashboard started by this host is running.",
                ))
                with (
                    mock.patch.dict(
                        sys.modules, {"playwright.sync_api": sync_api}),
                    mock.patch.dict(scope, {
                        "_free_port": lambda: 8232,
                        "_await_api": lambda *_args, **kwargs: (
                            kwargs.get("observe", lambda: None)()
                            or {"agents": [{
                                "identifier": "cost-agent-456",
                                "cost_day_value": 0.25,
                                "cost_week_value": 0.25,
                            }]}),
                        "_registered_dashboard_pid": lambda *_args: 42,
                        "_api": lambda _port: {"agents": [{
                            "identifier": "cost-agent-456",
                            "cost_day_value": 0.25,
                            "cost_week_value": 0.25,
                        }]},
                        "_verify_cost_capture": cost_probe,
                        "_await_dashboard_cost": lambda *_args: None,
                        "_verify_cost_attribution": lambda *_args: None,
                        "_run": lambda *_args, **_kwargs: mock.Mock(
                            stdout=next(dashboard_lists)),
                        "_port_answers": lambda _port: False,
                        "_action_count": lambda *_args: 0,
                        "_await_action": lambda *_args: None,
                        "_await_dashboard_run": lambda *_args: "abc123",
                        "_browser_executable": lambda: Path("browser.exe"),
                        "subprocess": mock.Mock(
                            Popen=mock.Mock(return_value=process),
                            run=mock.Mock(
                                return_value=mock.Mock(returncode=0))),
                        "os": mock.Mock(name="nt"),
                    }),
                ):
                    scope["os"].name = "nt"
                    with self.assertRaisesRegex(
                            RuntimeError, "start control never appeared"):
                        dashboard_actions(
                            Path("agents-live.exe"), Path("C:/repo"),
                            "sample-123", "sample", baseline,
                            "cost-agent-456")
                refresh_lines.nth.assert_called_once_with(1)
                self.assertEqual(["health-ready", "run"], action_order[:2])
            cost_probe.assert_not_called()

    def test_dashboard_posix_cleanup_escalates_process_group(self) -> None:
        script = runpy.run_path(
            str(REPOSITORY / "tools" / "candidate-operational.py"))
        terminate = script["_terminate_dashboard"]
        scope = terminate.__globals__
        process = mock.Mock(pid=42)
        process.poll.return_value = None
        process.wait.side_effect = (
            subprocess.TimeoutExpired("dashboard", 10), 0)
        killpg = mock.Mock(side_effect=(None, None, ProcessLookupError()))
        operating_system = mock.Mock(name="posix")
        operating_system.name = "posix"
        operating_system.getpgid.return_value = 84
        operating_system.killpg = killpg
        posix_signals = mock.Mock(SIGTERM=15, SIGKILL=9)
        with mock.patch.dict(scope, {
            "os": operating_system,
            "signal": posix_signals,
        }):
            terminate(process)
        self.assertEqual([
            mock.call(84, 15),
            mock.call(84, 9),
            mock.call(84, 0),
        ], killpg.call_args_list)
        process.kill.assert_called_once_with()
        self.assertEqual(2, process.wait.call_count)

    def test_dashboard_cleanup_rejects_unconfirmed_survivors(self) -> None:
        script = runpy.run_path(
            str(REPOSITORY / "tools" / "candidate-operational.py"))
        terminate = script["_terminate_dashboard"]
        scope = terminate.__globals__
        windows_process = mock.Mock(pid=42)
        windows_process.poll.return_value = None
        windows_os = mock.Mock(name="nt")
        windows_os.name = "nt"
        with mock.patch.dict(scope, {
            "os": windows_os,
            "subprocess": mock.Mock(
                run=mock.Mock(return_value=mock.Mock(returncode=1))),
            "OperationalError": script["OperationalError"],
        }):
            with self.assertRaisesRegex(
                    script["OperationalError"],
                    "could not terminate dashboard process tree"):
                terminate(windows_process)

        posix_process = mock.Mock(pid=42)
        posix_process.poll.return_value = None
        posix_process.wait.side_effect = (
            subprocess.TimeoutExpired("dashboard", 10), 0)
        posix_os = mock.Mock(name="posix")
        posix_os.name = "posix"
        posix_os.getpgid.return_value = 84
        posix_os.killpg.return_value = None
        clock = iter(range(100))
        with mock.patch.dict(scope, {
            "os": posix_os,
            "signal": mock.Mock(SIGTERM=15, SIGKILL=9),
            "subprocess": subprocess,
            "time": mock.Mock(
                monotonic=mock.Mock(side_effect=lambda: next(clock)),
                sleep=mock.Mock()),
            "OperationalError": script["OperationalError"],
        }):
            with self.assertRaisesRegex(
                    script["OperationalError"],
                    "process group 84 survived cleanup"):
                terminate(posix_process)

    def test_dashboard_posix_cleanup_uses_group_after_launcher_exit(self) -> None:
        script = runpy.run_path(
            str(REPOSITORY / "tools" / "candidate-operational.py"))
        terminate = script["_terminate_dashboard"]
        scope = terminate.__globals__
        exited = mock.Mock(pid=42)
        exited.poll.return_value = 0

        posix_os = mock.Mock(name="posix")
        posix_os.name = "posix"
        posix_os.killpg.side_effect = (None, ProcessLookupError())
        with mock.patch.dict(scope, {
            "os": posix_os,
            "signal": mock.Mock(SIGTERM=15, SIGKILL=9),
        }):
            terminate(exited, process_group=84)
        self.assertEqual([
            mock.call(84, 15),
            mock.call(84, 0),
        ], posix_os.killpg.call_args_list)

    def test_dashboard_managed_stop_falls_back_to_live_launcher(self) -> None:
        script = runpy.run_path(
            str(REPOSITORY / "tools" / "candidate-operational.py"))
        stop = script["_stop_dashboard"]
        scope = stop.__globals__
        process = mock.Mock(pid=42)
        process.poll.return_value = None
        process.wait.return_value = 0
        commands: list[list[str]] = []

        def run(command, **_kwargs):
            commands.append(command)
            return mock.Mock(returncode=1 if len(commands) == 1 else 0)

        windows_os = mock.Mock(name="nt")
        windows_os.name = "nt"
        with mock.patch.dict(scope, {
            "os": windows_os,
            "subprocess": mock.Mock(run=mock.Mock(side_effect=run)),
            "_port_answers": mock.Mock(side_effect=(True, False)),
            "_verify_dashboard_stopped": lambda *_args: None,
        }):
            stop(
                Path("agents-live.exe"), Path("C:/repo"), 8232, process,
                process_group=None, dashboard_pid=84)
        self.assertEqual([
            ["agents-live.exe", "--repo", str(Path("C:/repo")),
             "dashboard", "stop", "--port", "8232"],
            ["taskkill", "/T", "/F", "/PID", "84"],
        ], commands)

    def test_dashboard_fallback_uses_retained_pid_after_launcher_exit(self) -> None:
        script = runpy.run_path(
            str(REPOSITORY / "tools" / "candidate-operational.py"))
        stop = script["_stop_dashboard"]
        scope = stop.__globals__
        process = mock.Mock(pid=42)
        process.poll.return_value = 0
        commands: list[list[str]] = []

        def run(command, **_kwargs):
            commands.append(command)
            return mock.Mock(returncode=1 if len(commands) == 1 else 0)

        windows_os = mock.Mock(name="nt")
        windows_os.name = "nt"
        with mock.patch.dict(scope, {
            "os": windows_os,
            "subprocess": mock.Mock(run=mock.Mock(side_effect=run)),
            "_port_answers": mock.Mock(side_effect=(True, False)),
            "_verify_dashboard_stopped": lambda *_args: None,
        }):
            stop(
                Path("agents-live.exe"), Path("C:/repo"), 8232, process,
                process_group=None, dashboard_pid=84)
        self.assertEqual(
            ["taskkill", "/T", "/F", "/PID", "84"], commands[1])

    def test_dashboard_readiness_failure_retains_registered_pid(self) -> None:
        script = runpy.run_path(
            str(REPOSITORY / "tools" / "candidate-operational.py"))
        dashboard_actions = script["_dashboard_actions"]
        scope = dashboard_actions.__globals__
        process = mock.Mock(pid=42)
        process.poll.return_value = 0
        taskkill = mock.Mock(return_value=mock.Mock(returncode=0))

        def fail_readiness(_process, _port, *, observe):
            observe()
            observe()
            raise script["OperationalError"]("dashboard failed readiness")

        dashboard_lists = iter((
            "No dashboard started by this host is running.",
            "No dashboard started by this host is running.",
        ))
        windows_os = mock.Mock(name="nt")
        windows_os.name = "nt"
        sync_api = mock.Mock(sync_playwright=mock.Mock())
        registered_pids = iter((None, 84))
        with (
            mock.patch.dict(sys.modules, {"playwright.sync_api": sync_api}),
            mock.patch.dict(scope, {
                "_free_port": lambda: 8232,
                "_await_api": fail_readiness,
                "_registered_dashboard_pid": lambda *_args: next(
                    registered_pids),
                "_run": lambda *_args, **_kwargs: mock.Mock(
                    stdout=next(dashboard_lists)),
                "_port_answers": lambda _port: False,
                "subprocess": mock.Mock(
                    Popen=mock.Mock(return_value=process),
                    run=taskkill,
                    DEVNULL=subprocess.DEVNULL,
                ),
                "os": windows_os,
            }),
        ):
            with self.assertRaisesRegex(
                    script["OperationalError"],
                    "dashboard failed readiness"):
                dashboard_actions(
                    Path("agents-live.exe"), Path("C:/repo"),
                    "sample-123", "sample", True,
                    "cost-agent-456")
        taskkill.assert_called_once_with(
            ["agents-live.exe", "--repo", str(Path("C:/repo")),
             "dashboard", "stop", "--port", "8232"],
            cwd=Path("C:/repo"), capture_output=True, text=True,
            encoding="utf-8", errors="replace", check=False)

    def test_candidate_acceptance_parses_dashboard_list_pid(self) -> None:
        script = runpy.run_path(
            str(REPOSITORY / "tools" / "candidate-operational.py"))
        registered_pid = script["_registered_dashboard_pid"]
        scope = registered_pid.__globals__
        from agents_live.cli.scripts import dashboards

        with (
            mock.patch.object(dashboards, "port_answers", return_value=True),
            mock.patch.dict(scope, {
                "_run": lambda *_args: mock.Mock(stdout=dashboards._table([{
                    "port": 8232,
                    "pid": 42,
                    "started": "2026-08-22T16:00:00+00:00",
                    "repo": "C:/repo",
                }])),
            }),
        ):
            self.assertEqual(
                42,
                registered_pid(
                    Path("agents-live.exe"), Path("C:/repo"), 8232))

    def test_candidate_acceptance_prefers_the_active_self_managed_command(self) -> None:
        release = runpy.run_path(str(REPOSITORY / "tools" / "release.py"))
        installed_cli = release["_installed_cli"]
        scope = installed_cli.__globals__
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            install_root = root / "self-managed"
            directory = install_root / "current" / (
                "Scripts" if os.name == "nt" else "bin")
            directory.mkdir(parents=True)
            filename = "agents-live.exe" if os.name == "nt" else "agents-live"
            managed = directory / filename
            managed.write_text("managed", encoding="utf-8")
            with mock.patch.dict(
                    scope["os"].environ,
                    {"AGENTS_LIVE_INSTALL_ROOT": str(install_root)}):
                self.assertEqual(str(managed.resolve()), installed_cli())

    def test_release_blob_validation_applies_git_clean_filters(self) -> None:
        release = runpy.run_path(str(REPOSITORY / "tools" / "release.py"))
        blob_id = release["_blob_id"]
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            subprocess.run(
                ["git", "init", "--quiet"], cwd=root, check=True)
            subprocess.run(
                ["git", "config", "core.autocrlf", "true"],
                cwd=root, check=True)
            path = root / "version.txt"
            blob_id.__globals__["ROOT"] = root
            actual = blob_id(path, b"version\r\n")
            expected = subprocess.run(
                ["git", "hash-object", "--stdin"],
                cwd=root, input=b"version\n", capture_output=True, check=True,
            ).stdout.decode("ascii").strip()
            self.assertEqual(expected, actual)

    def test_the_dashboard_resolves_the_cli_the_same_way_the_registry_does(self) -> None:
        """The dashboard runs in an isolated ``uv run --script``
        environment, so a child ``sys.executable -m agents_live.cli``
        cannot import the package the dashboard itself is using (#288).
        One resolver keeps the two callers from drifting apart again."""
        nicegui = mock.MagicMock()
        nicegui.app.get.side_effect = lambda _path: lambda function: function
        nicegui.ui.refreshable.side_effect = lambda function: function
        with mock.patch.dict(sys.modules, {"nicegui": nicegui}):
            from agents_live.cli.scripts import dashboard
            repo_root = Path("/repos/sample")
            with mock.patch.object(
                    repos, "cli_base",
                    return_value=["/env/bin/agents-live"]):
                argv = dashboard._command_argv(
                    "run", ["--name", "sample"],
                    repo_root=repo_root)
        self.assertEqual(
            ["/env/bin/agents-live", "--repo", str(repo_root), "--json",
             "run", "--name", "sample"],
            argv)
        source = Path(dashboard.__file__).read_text(encoding="utf-8")
        body = source.split("def _command_argv", 1)[1].split("\ndef ", 1)[0]
        self.assertNotIn("[sys.executable", body)

    def test_a_delegated_script_is_handed_the_cli_that_launched_it(self) -> None:
        """The handoff is what keeps an editable source run acting on the
        source instead of on the installed tool."""
        cli_main = importlib.import_module("agents_live.cli.main")
        completed = mock.Mock(returncode=0)
        with (
            mock.patch.object(cli_main.state, "resolve_root",
                              return_value=REPOSITORY),
            mock.patch.object(cli_main.state, "clear_root_cache"),
            mock.patch.object(cli_main.state, "cli_base",
                              return_value=["/env/bin/agents-live"]),
            mock.patch.object(cli_main.subprocess, "run",
                              return_value=completed) as run,
            mock.patch.object(cli_main.update_check, "interactive",
                              return_value=False),
        ):
            cli_main.main(["dashboard", "--port", "9000"])
        handed = run.call_args.kwargs["env"][state.CLI_ENV_VAR]
        self.assertEqual(["/env/bin/agents-live"], json.loads(handed))

    def test_the_cli_resolver_prefers_a_declared_prefix_then_an_environment(self) -> None:
        with mock.patch.dict(os.environ, {
                state.CLI_ENV_VAR: json.dumps(["/declared/agents-live"])}):
            self.assertEqual(["/declared/agents-live"], repos.cli_base())
        shim = Path("/env/agents-live")
        for broken in ("not json", "[]", '"string"', '[1, 2]'):
            with self.subTest(broken=broken):
                with (
                    mock.patch.dict(os.environ, {state.CLI_ENV_VAR: broken}),
                    mock.patch.object(repos, "_environment_shim",
                                      return_value=shim),
                ):
                    self.assertEqual([str(shim)], repos.cli_base())

    def test_the_environment_shim_only_answers_for_a_real_environment(self) -> None:
        """Walking up from the package would otherwise accept a personal
        ``~/bin/agents-live`` as the environment's entry point."""
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary).resolve()
            package = home / "src" / "agents_live" / "state"
            package.mkdir(parents=True)
            filename = hostruntime.executable_filename("agents-live")
            directory = "Scripts" if filename.endswith(".exe") else "bin"
            stray = home / directory
            stray.mkdir()
            (stray / filename).write_text("#!/bin/sh\n", encoding="utf-8")
            with (
                mock.patch.object(repos, "__file__",
                                  str(package / "registry.py")),
                mock.patch.object(repos.sys, "executable",
                                  str(home / "python")),
            ):
                # Not asserting None: a temp directory can sit under an
                # ancestor that is itself an environment. What must hold
                # is that the stray bin only answers once its own root
                # is marked as one.
                self.assertNotEqual(stray / filename,
                                    repos._environment_shim())
                (home / "pyvenv.cfg").write_text("home = /usr\n",
                                                 encoding="utf-8")
                self.assertEqual(stray / filename,
                                 repos._environment_shim())

    def test_the_dashboard_readiness_gate_asserts_actions_not_only_a_page(self) -> None:
        """A successful GET of ``/`` proves only that NiceGUI bound a
        port; the rows and their action flags are websocket-rendered and
        absent from that response (#279)."""
        gate = (REPOSITORY / "tools" / "dashboard-readiness.py").read_text(
            encoding="utf-8")
        for token in ("/api/agents", "can_pause", "can_activate", "--dev"):
            with self.subTest(token=token):
                self.assertIn(token, gate)
        self.assertIn("tools/dashboard-readiness.py", self._gate_text())

    @unittest.skipUnless(os.name == "nt", "Windows console control events")
    def test_dashboard_readiness_clears_inherited_ctrl_c_ignore(self) -> None:
        gate = REPOSITORY / "tools" / "dashboard-readiness.py"
        probe = r'''
import ctypes
import runpy
import subprocess
import sys

kernel = ctypes.WinDLL("kernel32", use_last_error=True)
if not kernel.SetConsoleCtrlHandler(None, True):
    raise ctypes.WinError(ctypes.get_last_error())
readiness = runpy.run_path(sys.argv[1])
readiness.get("_enable_windows_ctrl_c", lambda: None)()
startup = subprocess.STARTUPINFO()
startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
startup.wShowWindow = subprocess.SW_HIDE
child = subprocess.Popen(
    [sys.executable, "-u", "-c",
     "import signal, sys, time; "
     "signal.signal(signal.SIGINT, lambda signum, frame: sys.exit(0)); "
     "print('ready', flush=True); time.sleep(60)"],
    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    creationflags=subprocess.CREATE_NEW_CONSOLE, startupinfo=startup)
try:
    if child.stdout.readline().strip() != "ready":
        raise RuntimeError("interrupt probe did not start")
    readiness["_assert_interrupt_shutdown"](
        child, readiness["_free_port"](), "interrupt probe")
finally:
    if child.poll() is None:
        child.kill()
        child.wait(timeout=10)
'''
        result = subprocess.run(
            [sys.executable, "-c", probe, str(gate)],
            capture_output=True, text=True, timeout=45,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)

    def test_dashboard_readiness_plans_release_and_focused_ux_evidence(self) -> None:
        gate = REPOSITORY / "tools" / "dashboard-readiness.py"

        release = subprocess.run(
            [sys.executable, str(gate), "--plan"],
            cwd=REPOSITORY, capture_output=True, text=True,
        )
        self.assertEqual(0, release.returncode, release.stderr)
        self.assertEqual([
            {
                "mode": "normal",
                "scenarios": [
                    "startup", "layout", "continuity", "repositories",
                    "disconnect",
                ],
                "viewports": ["desktop", "wide", "mobile"],
            },
            {
                "mode": "all-repos",
                "scenarios": ["startup", "aggregate"],
                "viewports": [],
            },
            {
                "mode": "dev",
                "scenarios": ["startup"],
                "viewports": [],
            },
        ], json.loads(release.stdout)["runs"])

        focused = subprocess.run(
            [
                sys.executable, str(gate), "--plan", "--editable",
                "--launch-mode", "normal", "--scenario", "continuity",
                "--viewport", "desktop",
            ],
            cwd=REPOSITORY, capture_output=True, text=True,
        )
        self.assertEqual(0, focused.returncode, focused.stderr)
        self.assertEqual({
            "artifact": "source",
            "runs": [{
                "mode": "normal",
                "scenarios": ["startup", "continuity"],
                "viewports": ["desktop"],
            }],
        }, json.loads(focused.stdout))

        invalid = subprocess.run(
            [sys.executable, str(gate), "--plan", "--viewport", "mobile"],
            cwd=REPOSITORY, capture_output=True, text=True,
        )
        self.assertEqual(2, invalid.returncode)
        self.assertIn(
            "--viewport requires the layout or continuity scenario",
            invalid.stderr,
        )

    def test_dashboard_readiness_isolates_inherited_installation_and_registry(self) -> None:
        readiness = runpy.run_path(
            str(REPOSITORY / "tools" / "dashboard-readiness.py"))
        with isolated_host() as (root, _host):
            with mock.patch.dict(os.environ, {
                    "AGENTS_LIVE_INSTALL_ROOT": str(root / "unrelated-install"),
                    "XDG_CONFIG_HOME": str(root / "unrelated-config"),
                    "AGENTS_LIVE_REPO": str(root / "unrelated-repository"),
                    "PYTHONUTF8": "0",
                    "PYTHONIOENCODING": "cp1252"}):
                readiness["_fixture"](root)
                environment = readiness["_environment"](root)
                self.assertEqual("1", environment["PYTHONUTF8"])
                self.assertEqual("utf-8", environment["PYTHONIOENCODING"])
                with mock.patch.dict(os.environ, environment):
                    self.assertEqual(
                        root / "installation", deploy.layout.installation_root())
                    self.assertEqual(
                        {"readiness": str(root)}, repos.load()["repos"])
                    self.assertEqual(root, paths.resolve_root())

    def test_dashboard_readiness_accepts_a_slow_healthy_api(self) -> None:
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                threading.Event().wait(2.2)
                self.send_response(200)
                self.end_headers()
                with contextlib.suppress(ConnectionError):
                    self.wfile.write(b'{"agents": [{"name": "fixture"}]}')

            def log_message(self, *args):
                pass

        readiness = runpy.run_path(
            str(REPOSITORY / "tools" / "dashboard-readiness.py"))
        with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
            worker = threading.Thread(target=server.serve_forever)
            worker.start()
            try:
                result = readiness["_api_agents"](server.server_port)
                self.assertEqual({"agents": [{"name": "fixture"}]}, result)
            finally:
                server.shutdown()
                worker.join(timeout=5)

    def test_dashboard_readiness_does_not_read_a_running_child_to_eof(self) -> None:
        readiness = runpy.run_path(
            str(REPOSITORY / "tools" / "dashboard-readiness.py"))
        process = subprocess.Popen(
            [sys.executable, "-c", "import sys; sys.stdin.read()"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        finished = threading.Event()

        def collect():
            readiness["_output"](process)
            finished.set()

        worker = threading.Thread(target=collect)
        worker.start()
        try:
            self.assertTrue(finished.wait(1), "failure output blocked on a live child")
        finally:
            process.kill()
            process.wait(timeout=5)
            worker.join(timeout=5)
            process.stdin.close()
            process.stdout.close()

    def test_dashboard_readiness_does_not_block_a_noisy_server(self) -> None:
        readiness = runpy.run_path(
            str(REPOSITORY / "tools" / "dashboard-readiness.py"))
        child = """
import json
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer

assert sys.flags.utf8_mode == 1
assert sys.stdout.encoding.lower().replace("-", "") == "utf8"
for _ in range(2048):
    print("dashboard diagnostic " + "x" * 128, flush=True)
sys.stdout.buffer.write(b"\\xe9\\n")
sys.stdout.buffer.flush()
if sys.argv[1] == "fail":
    print("noisy-server-failure", flush=True)
    sys.exit(23)
payload = json.dumps({"agents": [{
    "name": "readiness-agent", "state": "started",
    "can_pause": True, "can_activate": False,
    "watcher_liveness": "missing", "unhealthy": True,
    "health": "Failing: newest run; Watcher missing",
    "action_reasons": "Start: Already active; Claim: unavailable",
}]}).encode()
class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(payload)
    def log_message(self, *args):
        pass
port = int(sys.argv[sys.argv.index("--port") + 1])
try:
    HTTPServer(("127.0.0.1", port), Handler).serve_forever()
except KeyboardInterrupt:
    pass
"""
        # This startup-only journey needs no browser; keep the exception
        # import available without adding Playwright to the source suite.
        browser_errors = mock.Mock(TimeoutError=TimeoutError)
        check = readiness["_check"]
        with isolated_host() as (root, _host), \
                mock.patch.dict(sys.modules, {
                    "playwright": mock.Mock(),
                    "playwright.sync_api": browser_errors,
                }), \
                mock.patch.dict(check.__globals__, {
                    "READY_TIMEOUT_S": 5.0,
                    "POLL_INTERVAL_S": 0.05,
                    "_assert_loopback_requests": mock.Mock(),
                }):
            for outcome in ("serve", "fail"):
                with self.subTest(outcome=outcome):
                    arguments = dict(
                        launcher=[sys.executable, "-u", "-c", child, outcome],
                        directory=root,
                        environment=readiness["_environment"](root),
                        dev=False, source=True, direct=False,
                        scenarios=("startup",), viewport_names=(),
                    )
                    if outcome == "fail":
                        with self.assertRaisesRegex(
                                readiness["ReadinessError"],
                                "noisy-server-failure"):
                            check(**arguments)
                    else:
                        check(**arguments)

    def test_dashboard_readiness_waits_for_new_action_completion(self) -> None:
        readiness = runpy.run_path(
            str(REPOSITORY / "tools" / "dashboard-readiness.py"))
        wait = readiness["_await_aggregate_run"]
        with mock.patch.dict(wait.__globals__, {
                "_aggregate_completions": mock.Mock(return_value={"old"})
        }), mock.patch("time.monotonic", side_effect=[0, 0, 181]), \
                mock.patch("time.sleep"):
            with self.assertRaises(readiness["ReadinessError"]):
                wait(Path("fixture"), "agent", "dev", {"old"})
        with mock.patch.dict(wait.__globals__, {
                "_aggregate_completions": mock.Mock(
                    side_effect=[{"old"}, {"old", "new"}])
        }), mock.patch("time.monotonic", return_value=0), \
                mock.patch("time.sleep") as pause:
            wait(Path("fixture"), "agent", "dev", {"old"})
            pause.assert_called_once()

    def test_dashboard_readiness_preserves_watcher_observation_truth(self) -> None:
        readiness = runpy.run_path(
            str(REPOSITORY / "tools" / "dashboard-readiness.py"))
        assert_row = readiness["_assert_row"]

        for liveness, label in (
                ("missing", "Watcher missing"),
                ("unavailable", "Watcher unavailable")):
            with self.subTest(liveness=liveness):
                assert_row({"agents": [{
                    "name": "readiness-agent",
                    "state": "started",
                    "can_pause": True,
                    "can_activate": False,
                    "watcher_liveness": liveness,
                    "unhealthy": True,
                    "health": f"Failing: newest run; {label}",
                    "action_reasons": "Start: Already active; Claim: unavailable",
                }]}, "packaged", started=True)


class TestRepositoryDiscoveryRoots(TempRepository):
    """Which files in a repository are Agents Live agents (#388).

    Discovery reaches the project skill directories that Claude and
    Copilot tooling already use, so the rule that keeps a repository
    honest is metadata: a guidance skill in a shared root belongs to its
    own client, and only a definition that opts in with ``agents-live.*``
    is runnable here. The other half of the decision is that the new
    roots are added, never substituted: a declared ``agent_directories``
    list still extends the standard roots, so no repository loses a
    definition it discovers today.
    """

    def definition(self, path: Path, name: str, *,
                   metadata: bool = True, declared: str | None = None) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        lines = ["---", f"name: {declared or name}",
                 "description: A portable test definition."]
        if metadata:
            lines += ["metadata:",
                      '  agents-live.schema-version: "1"',
                      '  agents-live.selector: "fake"']
        lines += ["---", "Do the work.", ""]
        path.write_text("\n".join(lines), encoding="utf-8")
        return path

    def names(self, root: Path | None = None) -> set[str]:
        return {spec.name for spec in agent.discover(root or self.root).specs}

    def test_client_skill_roots_are_searched_but_only_ours_run(self) -> None:
        """The operator-guidance payload lives in `.claude/skills/`.

        Listing it as a runnable agent would offer Start and Run actions
        for a document, and the same root holds every unrelated skill the
        user's coding agent reads.
        """
        self.definition(
            self.root / ".claude" / "skills" / "reviewer" / "SKILL.md", "reviewer")
        self.definition(
            self.root / ".github" / "skills" / "summarizer" / "SKILL.md", "summarizer")
        self.definition(
            self.root / ".agents" / "skills" / "digest.md", "digest")
        self.definition(
            self.root / ".claude" / "skills" / "agents-live" / "SKILL.md",
            "agents-live", metadata=False)

        self.assertEqual({"reviewer", "summarizer", "digest"}, self.names())
        self.assertEqual(
            (self.root / ".claude" / "skills" / "reviewer" / "SKILL.md").resolve(),
            agent.load("reviewer", root=self.root).prompt_path)

    def test_a_broken_skill_is_reported_only_when_it_claims_to_be_ours(
            self) -> None:
        """Silence and a report are both wrong for the other case.

        A malformed definition that declares execution metadata is one
        the user expects to run, so hiding it strands them. A malformed
        skill that never mentions Agents Live is another tool's file, and
        reporting it turns every foreign edit into our error.
        """
        ours = self.root / ".claude" / "skills" / "ours" / "SKILL.md"
        ours.parent.mkdir(parents=True)
        ours.write_text(
            "---\nname: ours\ndescription: [invalid\nmetadata:\n"
            '  agents-live.selector: "fake"\n---\nDo the work.\n',
            encoding="utf-8",
        )
        self.definition(
            self.root / ".claude" / "skills" / "theirs" / "SKILL.md",
            "theirs", metadata=False, declared="also-mismatched")
        body_mention = (
            self.root / ".claude" / "skills" / "body-mention" / "SKILL.md")
        body_mention.parent.mkdir(parents=True)
        body_mention.write_text(
            "---\nname: body-mention\ndescription: [invalid\n---\n"
            "This guide mentions agents-live.selector in its prose.\n",
            encoding="utf-8",
        )

        discovery = agent.discover(self.root)
        self.assertEqual((), discovery.specs)
        self.assertEqual(
            [(self.root / ".claude" / "skills" / "ours" / "SKILL.md").resolve()],
            [item.path for item in discovery.broken])

    def test_unterminated_owned_client_skill_is_reported_broken(self) -> None:
        ours = self.root / ".github" / "skills" / "ours" / "SKILL.md"
        ours.parent.mkdir(parents=True)
        ours.write_text(
            "---\nname: ours\ndescription: Broken while being edited.\n"
            "metadata:\n  agents-live.selector: fake\n",
            encoding="utf-8",
        )
        foreign = self.root / ".agents" / "skills" / "foreign" / "SKILL.md"
        foreign.parent.mkdir(parents=True)
        foreign.write_text(
            "---\nname: foreign\ndescription: Broken foreign skill.\n",
            encoding="utf-8",
        )

        discovery = agent.discover(self.root)

        self.assertEqual((), discovery.specs)
        self.assertEqual([ours.resolve()], [
            item.path for item in discovery.broken
        ])
        self.assertIn("unterminated frontmatter", discovery.broken[0].message)

    def test_declared_directories_extend_the_standard_roots(self) -> None:
        """Configuration adds roots; it never takes one away.

        A repository that named `Email` under 6.x discovers `Agents/`
        too, and upgrading must not silently drop it. Substituting the
        declared list for the standard set would strand every definition
        in `Agents/` the moment the key appears.
        """
        self.definition(self.root / "Agents" / "native" / "SKILL.md", "native")
        self.definition(self.root / "Email" / "digest" / "SKILL.md", "digest")
        config = self.root / ".agents-live.toml"

        config.write_text('agent_directories = ["Email"]\n', encoding="utf-8")
        self.assertEqual({"digest", "native"}, self.names())

        config.write_text(
            'agent_directories = ["Agents", "Email"]\n', encoding="utf-8")
        self.assertEqual({"digest", "native"}, self.names())

    def test_an_empty_directory_list_still_searches_the_standard_roots(
            self) -> None:
        """`[]` keeps meaning "add nothing", as it does today.

        Reading it as "search nothing" is a defensible design, but it
        would stop a repository that ships `agent_directories = []` from
        finding the definitions it runs now, so that reading waits for a
        release that may break behavior.
        """
        self.definition(self.root / "Agents" / "digest" / "SKILL.md", "digest")
        (self.root / ".agents-live.toml").write_text(
            "agent_directories = []\n", encoding="utf-8")

        self.assertEqual({"digest"}, self.names())

    def test_a_declared_client_root_belongs_to_the_repository(self) -> None:
        """Naming `.claude/skills` claims it.

        A repository that already listed that directory in
        `agent_directories` discovered everything in it under 6.x.
        Applying the metadata rule to a root the repository asked for
        would remove definitions it runs today.
        """
        self.definition(
            self.root / ".claude" / "skills" / "guide" / "SKILL.md",
            "guide", metadata=False)

        self.assertEqual(set(), self.names())

        (self.root / ".agents-live.toml").write_text(
            'agent_directories = [".claude/skills"]\n', encoding="utf-8")
        self.assertEqual({"guide"}, self.names())

    def test_one_file_reached_by_two_roots_is_one_candidate(self) -> None:
        self.definition(self.root / "Agents" / "digest" / "SKILL.md", "digest")
        (self.root / ".agents-live.toml").write_text(
            'agent_directories = ["Agents", "./Agents"]\n', encoding="utf-8")

        self.assertEqual(1, len(agent.discover(self.root).specs))
        self.assertEqual("digest", agent.load("digest", root=self.root).name)

    def test_a_new_client_skill_does_not_capture_an_existing_name(self) -> None:
        """6.x adds discovery sources without re-routing commands.

        A repository that already runs `Agents/digest` must keep running
        it after `.claude/skills/digest` becomes visible; turning that
        into an ambiguity error would break working automation on
        upgrade. Two definitions in Agents Live's own roots stay
        ambiguous, because neither is the established answer.
        """
        native = self.definition(
            self.root / "Agents" / "digest" / "SKILL.md", "digest")
        self.definition(
            self.root / ".claude" / "skills" / "digest" / "SKILL.md", "digest")

        self.assertEqual(
            native.resolve(), agent.load("digest", root=self.root).prompt_path)

        self.definition(self.root / "Email" / "digest.md", "digest")
        (self.root / ".agents-live.toml").write_text(
            'agent_directories = ["Agents", "Email"]\n', encoding="utf-8")
        with self.assertRaisesRegex(agent.DefinitionError, "ambiguous"):
            agent.load("digest", root=self.root)


class TestCrossRepositoryResolution(TempRepository):
    """Which repository answers a bare agent name (#388).

    Registration enrolls a repository in this host's managed set, so a
    name that exactly one registered repository defines should not
    require the user to remember where it lives. The decisions here are
    what happens when nothing answers, when two repositories answer, and
    when the user already said which repository to use - the last one
    being what keeps a scheduled invocation inside its own project.
    """

    def repository(self, name: str) -> Path:
        root = self.root / name
        (root / "Agents").mkdir(parents=True)
        repos.ensure_registered(root)
        return root.resolve()

    def definition(self, root: Path, name: str) -> Path:
        directory = root / "Agents" / name
        directory.mkdir(parents=True, exist_ok=True)
        prompt = directory / "SKILL.md"
        prompt.write_text("\n".join([
            "---",
            f"name: {name}",
            "description: A portable test definition.",
            "metadata:",
            '  agents-live.schema-version: "1"',
            '  agents-live.selector: "fake"',
            "---",
            "Do the work.",
            "",
        ]), encoding="utf-8")
        return prompt

    @contextlib.contextmanager
    def unpinned(self):
        """No repository named on the command line or in the environment."""
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop(paths.ENV_VAR, None)
            yield

    def test_a_unique_name_selects_its_repository(self) -> None:
        notes = self.repository("notes")
        life = self.repository("life")
        prompt = self.definition(notes, "email-reviewer")

        with self.unpinned():
            resolution = resolve.resolve("email-reviewer", root=life)

        self.assertTrue(resolution.fallback)
        self.assertEqual(notes, resolution.root)
        self.assertEqual(prompt.resolve(), resolution.spec.prompt_path)

    def test_a_shared_name_refuses_and_qualifies_both_choices(self) -> None:
        notes = self.repository("notes")
        life = self.repository("life")
        self.definition(notes, "git-sync")
        self.definition(life, "git-sync")

        with self.unpinned(), self.assertRaises(resolve.AmbiguousAgent) as raised:
            resolve.resolve("git-sync", root=self.root, action="start")

        message = str(raised.exception)
        self.assertIn("ambiguous across registered repositories", message)
        self.assertIn("life/git-sync-", message)
        self.assertIn("notes/git-sync-", message)
        self.assertIn("--repo <repository> start", message)

    def test_stop_does_not_choose_the_first_registered_repository(self) -> None:
        notes = self.repository("notes")
        life = self.repository("life")
        self.definition(notes, "git-sync")
        self.definition(life, "git-sync")
        error = io.StringIO()

        with (
            self.unpinned(),
            contextlib.redirect_stderr(error),
            mock.patch.object(stop.paths, "resolve_root", return_value=self.root),
            mock.patch.object(stop.lifecycle, "converge") as converge,
        ):
            code = stop.main(["--name", "git-sync", "--dry-run"])

        self.assertEqual(1, code)
        self.assertIn("ambiguous across registered repositories", error.getvalue())
        self.assertIn("life/git-sync-", error.getvalue())
        self.assertIn("notes/git-sync-", error.getvalue())
        converge.assert_not_called()

    def test_stop_keeps_a_local_answer_and_warns_about_a_registered_one(
            self) -> None:
        notes = self.repository("notes")
        life = self.repository("life")
        local = self.definition(notes, "git-sync")
        self.definition(life, "git-sync")
        identifier = agent.load(str(local), root=notes).identifier
        state.replace(notes, {identifier})
        error = io.StringIO()

        with (
            self.unpinned(),
            contextlib.redirect_stderr(error),
            mock.patch.object(stop.paths, "resolve_root", return_value=notes),
            mock.patch.object(stop.lifecycle, "converge") as converge,
        ):
            converge.return_value.failed = ()
            code = stop.main(["--name", "git-sync", "--dry-run"])

        self.assertEqual(0, code)
        self.assertIn("life/git-sync-", error.getvalue())
        converge.assert_called_once_with(
            removals={notes: {identifier}}, dry_run=True)

    def test_stop_reports_a_missing_name_without_a_traceback(self) -> None:
        error = io.StringIO()

        with (
            self.unpinned(),
            contextlib.redirect_stderr(error),
            mock.patch.object(stop.paths, "resolve_root", return_value=self.root),
            mock.patch.object(stop.lifecycle, "converge") as converge,
        ):
            code = stop.main(["--name", "absent", "--dry-run"])

        self.assertEqual(1, code)
        self.assertIn("definition not found: absent", error.getvalue())
        converge.assert_not_called()

    def test_lifecycle_dry_run_resolves_registered_target_from_unregistered_cwd(self) -> None:
        from agents_live.cli.main import main

        (self.root / ".agents-live.toml").write_text("", encoding="utf-8")
        notes = self.repository("notes")
        self.definition(notes, "remote-work")
        before = repos.config_path().read_bytes()
        registrations = [record for record in obs.load(obs.files(paths.host_logs_dir()))
                 if record.get("operation") == "repo-register"]
        with isolated_host(self.root), self.unpinned(), mock.patch.object(Path, "cwd", return_value=self.root):
            self.assertNotIn(str(self.root), repos.load()["repos"].values())
            for command in ("start", "stop"):
                for selection in (["remote-work", "--dry-run"], ["--name=remote-work", "-n"]):
                    with (
                        self.subTest(command=command, selection=selection),
                        contextlib.redirect_stdout(io.StringIO()),
                        contextlib.redirect_stderr(io.StringIO()),
                    ):
                        paths.clear_cache()
                        self.assertEqual(0, main([command, *selection]))
                    self.assertEqual(before, repos.config_path().read_bytes())
            self.assertEqual(registrations, [record for record in obs.load(obs.files(paths.host_logs_dir()))
                                            if record.get("operation") == "repo-register"])

    def test_a_missing_name_reports_where_it_looked(self) -> None:
        notes = self.repository("notes")
        with self.unpinned(), self.assertRaises(agent.DefinitionNotFound) as raised:
            resolve.resolve("absent", root=self.root)
        self.assertIn(str(notes), str(raised.exception))

    def test_an_explicit_repository_narrows_the_search(self) -> None:
        """`--repo` is a decision, not a hint.

        It exports the repository environment variable, which is also how
        every persisted invocation pins its project. Searching past it
        would let a scheduled run fire an agent from another repository
        that happens to share the name.
        """
        notes = self.repository("notes")
        life = self.repository("life")
        self.definition(notes, "email-reviewer")

        os.environ[paths.ENV_VAR] = str(life)
        with self.assertRaises(agent.DefinitionNotFound) as raised:
            resolve.resolve("email-reviewer", root=life)
        self.assertNotIn(str(notes), str(raised.exception))

    def test_a_local_answer_survives_and_warns_about_the_other_repository(
            self) -> None:
        notes = self.repository("notes")
        life = self.repository("life")
        here = self.definition(notes, "git-sync")
        self.definition(life, "git-sync")

        with self.unpinned():
            resolution = resolve.resolve("git-sync", root=notes)

        self.assertFalse(resolution.fallback)
        self.assertEqual(here.resolve(), resolution.spec.prompt_path)
        self.assertIn("life/git-sync-", resolution.warning or "")

    def test_selection_does_not_follow_registration_order(self) -> None:
        notes = self.repository("notes")
        life = self.repository("life")
        self.definition(notes, "git-sync")
        self.definition(life, "git-sync")
        registry = repos.config_path()
        forward = registry.read_text(encoding="utf-8")
        reversed_entries = "\n".join([
            "[repos]",
            f'"notes" = {json.dumps(str(notes))}',
            f'"life" = {json.dumps(str(life))}',
            "",
        ])
        self.assertNotEqual(forward, reversed_entries)

        messages = []
        for content in (forward, reversed_entries):
            registry.write_text(content, encoding="utf-8")
            with self.unpinned(), self.assertRaises(
                    resolve.AmbiguousAgent) as raised:
                resolve.resolve("git-sync", root=self.root)
            messages.append(str(raised.exception))

        self.assertEqual(messages[0], messages[1])


class TestCoordinatorCheck(unittest.TestCase):
    """The coordinator tracker reports changes only, with bands and exit codes."""

    def setUp(self) -> None:
        self.tool = runpy.run_path(str(REPOSITORY / "tools" / "coordinator-check.py"))
        self.now = datetime(2026, 11, 22, 12, 0, tzinfo=timezone.utc)

    def finding(self, key: str, band: str, text: str = "") -> object:
        return self.tool["Finding"](key, band, text or f"{key} {band}")

    def test_compare_reports_changes_only_and_reminds_unchanged_red(self) -> None:
        compare = self.tool["compare"]
        lines, state = compare({}, [self.finding("a", "red"), self.finding("b", "concern"),
                                    self.finding("c", "ok")], self.now)
        self.assertEqual(lines, ["RED a red", "CONCERN b concern"])

        lines, state = compare(state, [self.finding("a", "red"), self.finding("b", "concern")],
                               self.now + timedelta(minutes=20))
        self.assertEqual(lines, [])

        later = self.now + timedelta(hours=2, minutes=1)
        lines, state = compare(state, [self.finding("a", "red"), self.finding("b", "ok", "b fine")],
                               later)
        self.assertEqual(lines, ["RED (still) a red", "CLEARED b fine"])
        self.assertEqual(state["a"]["reported_at"], later.isoformat())

        lines, state = compare(state, [self.finding("a", "carry")], later)
        self.assertEqual((lines, list(state)), ([], ["a"]))
        lines, _ = compare(state, [], later)
        self.assertEqual(lines, ["CLEARED a red"])

    def test_worktree_stall_hygiene_and_unpublished_commits(self) -> None:
        tree = self.tool["Worktree"]
        classify = self.tool["classify_worktree"]
        stall = timedelta(minutes=20)
        old = self.now - timedelta(hours=3)
        recent = self.now - timedelta(minutes=5)
        cases = [
            (tree("w", "b", True, False, 0, old), None, "concern", "STALLED"),
            (tree("w", "b", False, False, 1, old), {"number": 1}, "concern", "STALLED"),
            (tree("w", "b", True, False, 0, recent), None, "ok", "active"),
            (tree("w", "b", False, True, 0, old), None, "concern", "removable"),
            (tree("w", "b", False, True, 0, recent), None, "ok", "quiet"),
            (tree("w", "b", False, False, 2, recent), None, "concern", "2 commit(s) on no open PR"),
        ]
        for worktree, pr, band, text in cases:
            finding = classify(worktree, pr, self.now, stall)
            self.assertEqual(finding.band, band, worktree)
            self.assertIn(text, finding.text)

    def test_pr_bands(self) -> None:
        classify = self.tool["classify_pr"]
        failing = {"number": 1, "mergeStateStatus": "CLEAN",
                   "statusCheckRollup": [{"status": "COMPLETED", "conclusion": "FAILURE"}]}
        self.assertEqual(classify(failing).band, "red")
        self.assertEqual(classify({"number": 2, "mergeStateStatus": "DIRTY"}).band, "red")
        self.assertEqual(classify({"number": 3, "mergeStateStatus": "DIRTY", "isDraft": True}).band,
                         "concern")
        self.assertEqual(classify({"number": 4, "mergeStateStatus": "UNKNOWN"}).band, "carry")
        ready = classify({"number": 5, "mergeStateStatus": "CLEAN",
                          "statusCheckRollup": [{"status": "COMPLETED", "conclusion": "SUCCESS"}]})
        self.assertIn("ready for a merge decision", ready.text)

    def test_main_exit_codes_state_and_path_masking(self) -> None:
        tool = self.tool
        home = str(Path.home())
        results = iter([
            ([self.finding("x", "concern", f"edits in {home}\\repo")], ["MAIN-NEW 1 commit(s)"], {}, False),
            ([self.finding("x", "concern", "same")], [], {}, False),
            ([self.finding("x", "unknown", "lookup failed")], [], {}, True),
        ])
        main = tool["main"]
        main.__globals__["collect"] = lambda *_args: next(results)
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / "state.json"
            with contextlib.redirect_stdout(io.StringIO()) as first:
                self.assertEqual(main(["--state", str(state)]), 1)
            self.assertNotIn(home, first.getvalue())
            self.assertIn("~", first.getvalue())
            with contextlib.redirect_stdout(io.StringIO()) as second:
                self.assertEqual(main(["--state", str(state)]), 0)
            self.assertEqual(second.getvalue(), "")
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(main(["--state", str(state)]), 2)
            self.assertEqual(json.loads(state.read_text(encoding="utf-8"))["findings"]["x"]["band"],
                             "unknown")

    def test_corrupt_state_lock_contention_and_board_liveness(self) -> None:
        tool = self.tool
        main = tool["main"]
        main.__globals__["collect"] = lambda *_args: ([], [], {}, False)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state = root / "state.json"
            state.write_text("{not valid json", encoding="utf-8")
            with contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(main(["--state", str(state)]), 2)
            self.assertIn("UNKNOWN state file unreadable or corrupt", out.getvalue())
            self.assertEqual(
                json.loads(state.read_text(encoding="utf-8"))["findings"]["state"]["band"],
                "unknown",
            )

            lock_path = state.with_suffix(".json.lock")
            lock_path.write_text("99999\n", encoding="utf-8")
            with contextlib.redirect_stdout(io.StringIO()) as locked_out:
                self.assertEqual(main(["--state", str(state)]), 2)
            self.assertIn("state lock held", locked_out.getvalue())
            lock_path.unlink()

            board_state = root / "board.json"
            check_board = tool["check_board_watch"]
            self.assertIsNone(check_board(board_state, self.now, 600, required=False))
            self.assertEqual(check_board(board_state, self.now, 600, required=True).band, "concern")
            board_state.write_text(json.dumps({"last_check_utc": "2026-11-22T11:55:00Z"}), encoding="utf-8")
            self.assertEqual(check_board(board_state, self.now, 600).band, "ok")
            board_state.write_text(json.dumps({"last_check_utc": "2026-11-22T11:40:00Z"}), encoding="utf-8")
            stale = check_board(board_state, self.now, 600)
            self.assertEqual(stale.band, "concern")
            self.assertIn("STALE board watcher", stale.text)

    def test_collect_exercises_real_git_repo_and_worktree(self) -> None:
        tool = self.tool
        collect = tool["collect"]
        git_env = {
            **os.environ,
            "GIT_AUTHOR_NAME": "Test",
            "GIT_AUTHOR_EMAIL": "test@example.com",
            "GIT_COMMITTER_NAME": "Test",
            "GIT_COMMITTER_EMAIL": "test@example.com",
        }
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            remote = base / "origin.git"
            primary = base / "repo"
            wt = base / "wt-feature"
            subprocess.run(["git", "init", "--bare", str(remote)], check=True, capture_output=True)
            subprocess.run(["git", "clone", str(remote), str(primary)], check=True, capture_output=True)
            subprocess.run(["git", "checkout", "-b", "main"], cwd=primary, check=True, capture_output=True)
            (primary / "README.md").write_text("v1\n", encoding="utf-8")
            subprocess.run(["git", "add", "README.md"], cwd=primary, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=primary, env=git_env, check=True, capture_output=True)
            subprocess.run(["git", "push", "-u", "origin", "main"], cwd=primary, check=True, capture_output=True)
            first_sha = subprocess.run(
                ["git", "rev-parse", "HEAD"], cwd=primary, check=True, capture_output=True, text=True
            ).stdout.strip()
            subprocess.run(["git", "worktree", "add", "-b", "feat/x", str(wt), "origin/main"],
                           cwd=primary, check=True, capture_output=True)
            (wt / "note.txt").write_text("wip\n", encoding="utf-8")
            subprocess.run(["git", "add", "note.txt"], cwd=wt, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "wip"], cwd=wt, env=git_env, check=True, capture_output=True)

            # Advance origin/main so MAIN-NEW and primary-behind are both detected.
            (primary / "README.md").write_text("v2\n", encoding="utf-8")
            subprocess.run(["git", "add", "README.md"], cwd=primary, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "second"], cwd=primary, env=git_env, check=True, capture_output=True)
            subprocess.run(["git", "push", "origin", "main"], cwd=primary, check=True, capture_output=True)
            subprocess.run(["git", "reset", "--hard", first_sha], cwd=primary, check=True, capture_output=True)

            g = collect.__globals__
            saved = {k: g[k] for k in ("ROOT", "open_prs", "registered_repos", "run")}
            orig_run = saved["run"]
            try:
                g["ROOT"] = primary
                g["open_prs"] = lambda: []
                g["registered_repos"] = lambda: []
                g["run"] = lambda args, cwd=primary, timeout=45: (
                    "agents-live 6.9.5" if args[:2] == ["agents-live", "--version"]
                    else orig_run(args, cwd=cwd, timeout=timeout)
                )
                findings, events, extra, failed = collect(
                    {"main": first_sha}, datetime.now(timezone.utc), timedelta(minutes=20), lambda s: s
                )
            finally:
                g.update(saved)

            self.assertFalse(failed)
            self.assertTrue(any(e.startswith("MAIN-NEW 1 commit(s)") for e in events), events)
            by_key = {f.key: f for f in findings}
            self.assertEqual(by_key["primary"].band, "concern")
            self.assertIn("behind origin/main", by_key["primary"].text)
            self.assertEqual(by_key["worktree:wt-feature"].band, "concern")
            self.assertIn("UNPUBLISHED", by_key["worktree:wt-feature"].text)
            self.assertNotEqual(extra["main"], first_sha)


class TestSteeringHook(unittest.TestCase):
    """The repository hooks that keep the CDL steering line from being skipped."""

    def setUp(self) -> None:
        self.hook = runpy.run_path(str(REPOSITORY / "tools" / "steering-hook.py"))
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)

    def transcript(self, *events: dict) -> str:
        path = Path(self.directory.name) / "events.jsonl"
        path.write_text(
            "".join(json.dumps(event) + "\n" for event in events) + "not json\n",
            encoding="utf-8")
        return str(path)

    @staticmethod
    def user(content: str) -> dict:
        return {"type": "user.message", "data": {"content": content}}

    @staticmethod
    def reply(content: str, tools: int = 0) -> dict:
        requests = [{"toolCallId": f"call-{n}", "name": "view"} for n in range(tools)]
        return {"type": "assistant.message",
                "data": {"content": content, "toolRequests": requests}}

    def test_transform_appends_reminder_once(self) -> None:
        transform = self.hook["transform"]
        output = transform({"transformedPrompt": "do the thing"})
        modified = output["modifiedTransformedPrompt"]
        self.assertTrue(modified.startswith("do the thing\n\n"))
        self.assertIn(self.hook["REMINDER"], modified)
        self.assertEqual(transform({"transformedPrompt": modified}), {})
        self.assertEqual(transform({"transformedPrompt": "  "}), {})

    def test_stop_blocks_steering_line_hidden_before_last_tool_call(self) -> None:
        path = self.transcript(
            self.user("earlier"), self.reply("Steering: earlier; done."),
            self.user("file two issues"),
            self.reply("Steering: new request; new goals: two issues; still "
                       "open: none; continue until: filed.", tools=1),
            self.reply("Filing the second issue.", tools=2),
            self.reply("Both issues are filed."))
        output = self.hook["stop"]({"transcriptPath": path})
        self.assertEqual(output["decision"], "block")
        self.assertIn("Steering:", output["reason"])

    def test_stop_allows_tool_turn_whose_final_message_has_steering_line(self) -> None:
        path = self.transcript(
            self.user("1a"), self.reply("", tools=1),
            self.reply("Next I'll read the worker back.", tools=1),
            self.reply("Steering: decision; new goals: none; still open: none; "
                       "continue until: merged.\n\nDone."))
        self.assertEqual(self.hook["stop"]({"transcriptPath": path}), {})

    def test_stop_allows_tool_free_reply_with_steering_line(self) -> None:
        path = self.transcript(
            self.user("status"),
            self.reply("\n**Steering:** question; new goals: none; still open: "
                       "none; continue until: answered.\n\nAll green."))
        self.assertEqual(self.hook["stop"]({"transcriptPath": path}), {})

    def test_stop_fails_open_and_allows_one_correction(self) -> None:
        stop = self.hook["stop"]
        missing = self.transcript(self.user("go"), self.reply("No line."))
        self.assertEqual(stop({"transcriptPath": missing,
                               "stop_hook_active": True}), {})
        self.assertEqual(stop({"transcriptPath": str(
            Path(self.directory.name) / "absent.jsonl")}), {})
        self.assertEqual(stop({}), {})
        no_reply = self.transcript(self.user("go"))
        self.assertEqual(stop({"transcriptPath": no_reply}), {})

    def test_hook_configs_invoke_existing_modes(self) -> None:
        copilot = json.loads(
            (REPOSITORY / ".github" / "hooks" / "steering.json").read_text(
                encoding="utf-8"))
        claude = json.loads(
            (REPOSITORY / ".claude" / "settings.json").read_text(encoding="utf-8"))
        commands = [entry["command"] for entries in copilot["hooks"].values()
                    for entry in entries]
        commands += [hook["command"]
                     for group in claude["hooks"]["UserPromptSubmit"]
                     for hook in group["hooks"]]
        self.assertEqual(set(copilot["hooks"]), {"userPromptTransformed", "agentStop"})
        for command in commands:
            mode = command.split()[-1]
            self.assertIn("tools/steering-hook.py", command)
            self.assertIn(mode, self.hook["MODES"])


class TestRunHidden(unittest.TestCase):
    """The windowless launcher relays output and exit codes, or detaches."""

    SCRIPT = REPOSITORY / "tools" / "run-hidden.py"

    def setUp(self) -> None:
        self.directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.directory, ignore_errors=True)

    def launch(self, *arguments: str, code: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, str(self.SCRIPT), *arguments, "--", sys.executable, "-c", code],
            capture_output=True, text=True, timeout=60, check=False)

    def test_relays_output_and_exit_code(self) -> None:
        result = self.launch(code="import sys; print('out'); print('err', file=sys.stderr); sys.exit(3)")
        self.assertEqual(result.returncode, 3)
        self.assertEqual(result.stdout.strip(), "out")
        self.assertEqual(result.stderr.strip(), "err")

    def test_log_appends_combined_output(self) -> None:
        log = self.directory / "run.log"
        log.write_text("before\n", encoding="utf-8")
        result = self.launch("--log", str(log),
                             code="import sys; print('out', flush=True); print('err', file=sys.stderr); sys.exit(4)")
        self.assertEqual((result.returncode, result.stdout), (4, ""))
        self.assertEqual(log.read_text(encoding="utf-8").split(), ["before", "out", "err"])

    def test_detach_prints_pid_and_returns_before_the_command_ends(self) -> None:
        log = self.directory / "detached.log"
        release = self.directory / "release"
        started = time.monotonic()
        result = self.launch(
            "--detach", "--log", str(log),
            code=("import pathlib, time\n"
                  f"release = pathlib.Path({str(release)!r})\n"
                  "deadline = time.monotonic() + 30\n"
                  "while not release.exists() and time.monotonic() < deadline: time.sleep(0.05)\n"
                  "print('done', flush=True)"))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(result.stdout.strip().isdigit(), result.stdout)
        self.assertLess(time.monotonic() - started, 25)
        self.assertFalse(log.exists() and "done" in log.read_text(encoding="utf-8"))
        release.touch()
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            if log.exists() and "done" in log.read_text(encoding="utf-8"):
                break
            time.sleep(0.05)
        self.assertIn("done", log.read_text(encoding="utf-8"))

    def test_missing_command_is_a_usage_error_and_unknown_program_exits_127(self) -> None:
        missing = subprocess.run([sys.executable, str(self.SCRIPT), "--"],
                                 capture_output=True, text=True, timeout=60, check=False)
        self.assertEqual(missing.returncode, 2)
        self.assertIn("no command given", missing.stderr)
        unknown = subprocess.run(
            [sys.executable, str(self.SCRIPT), "--", str(self.directory / "absent-program")],
            capture_output=True, text=True, timeout=60, check=False)
        self.assertEqual(unknown.returncode, 127)
        self.assertIn("cannot start", unknown.stderr)

    def test_creation_flags_hide_on_windows_and_pass_through_elsewhere(self) -> None:
        flags = runpy.run_path(str(self.SCRIPT))["creation_flags"]
        with mock.patch.object(sys, "platform", "linux"):
            self.assertEqual(flags(True), 0)
        if sys.platform == "win32":
            self.assertEqual(flags(False), subprocess.CREATE_NO_WINDOW)
            self.assertEqual(flags(True),
                             subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP)


class TestStartStopRecordAdminEvents(TempRepository):
    """Start and stop leave one admin event per affected agent (#591)."""

    def setUp(self) -> None:
        super().setUp()
        self.assertTrue(paths.host_logs_dir().is_relative_to(self.root))

    def _run(self, command, argv: list[str]) -> tuple[int, str]:
        output = io.StringIO()
        previous = runtime.current()
        runtime.configure(MemoryHost())
        try:
            with (
                contextlib.redirect_stdout(output),
                contextlib.redirect_stderr(output),
                mock.patch.object(lifecycle.repos, "load", return_value={
                    "repos": {"here": str(self.root)}, "default_repo": "here"}),
                mock.patch.object(sys, "argv", [
                    "agents-live", command.__name__.rsplit(".", 1)[-1],
                    *argv]),
            ):
                code = command.main(argv)
        finally:
            runtime.configure(previous)
        return code, output.getvalue()

    def _events(self) -> list[dict]:
        return [
            record for record in obs.load(obs.files(paths.host_logs_dir()))
            if record.get("operation") in {"agent-start", "agent-stop"}
        ]

    def _definition(self, name: str) -> str:
        self.skill(name, [
            'agents-live.selector: "fake"',
            'agents-live.schedule: "0 8 * * *"',
        ])
        return agent.load(name, root=self.root).identifier

    def test_start_then_stop_record_the_agent_and_its_state_change(self) -> None:
        identifier = self._definition("alpha")

        code, output = self._run(start, ["--name", "alpha"])
        self.assertEqual(0, code, output)
        code, output = self._run(stop, ["--name", "alpha"])
        self.assertEqual(0, code, output)

        started, stopped = self._events()
        for record, action, before, after in (
            (started, "start", "stopped", "started"),
            (stopped, "stop", "started", "stopped"),
        ):
            with self.subTest(action=action):
                self.assertEqual("admin", record["agent_name"])
                self.assertEqual(f"agent-{action}", record["operation"])
                self.assertEqual("ok", record["status"])
                self.assertEqual("ok", record["outcome"])
                self.assertEqual(identifier, record["target_agent"])
                self.assertEqual("alpha", record["target_name"])
                self.assertEqual(str(self.root), record["repository"])
                self.assertEqual(before, record["previous_state"])
                self.assertEqual(after, record["new_state"])
                self.assertIsNone(record["error_category"])
                self.assertIn(f"{action} --name alpha", record["command"])

    def test_start_all_records_one_event_per_agent(self) -> None:
        identifiers = {self._definition("alpha"), self._definition("beta")}

        code, output = self._run(start, ["--all"])

        self.assertEqual(0, code, output)
        events = self._events()
        self.assertEqual(identifiers, {item["target_agent"] for item in events})
        self.assertEqual(2, len(events))
        self.assertEqual(1, len({item["run_id"] for item in events}))
        self.assertEqual({"started"}, {item["new_state"] for item in events})

    def test_refused_and_failed_stops_record_an_error_category(self) -> None:
        identifier = self._definition("alpha")
        state.replace(self.root, {identifier})

        code, _ = self._run(stop, ["--name", "absent"])
        self.assertEqual(1, code)
        with mock.patch.object(
                stop.lifecycle, "converge",
                side_effect=lifecycle.CollectionUnavailable("busy")):
            code, _ = self._run(stop, ["--name", "alpha"])
        self.assertEqual(1, code)

        refused, failed = self._events()
        self.assertEqual(
            ("error", "refused", "DefinitionNotFound", "absent"),
            (refused["status"], refused["outcome"],
             refused["error_category"], refused["target_agent"]))
        self.assertEqual(
            ("error", "failed", "CollectionUnavailable", identifier,
             "started", "started"),
            (failed["status"], failed["outcome"], failed["error_category"],
             failed["target_agent"], failed["previous_state"],
             failed["new_state"]))

    def test_a_dry_run_records_nothing(self) -> None:
        self._definition("alpha")
        with mock.patch.object(start.repos, "require_registered"):
            code, output = self._run(start, ["--name", "alpha", "--dry-run"])
        self.assertEqual(0, code, output)
        self.assertEqual([], self._events())

    def test_logs_agent_filter_and_timeline_find_the_event(self) -> None:
        from agents_live import preflight
        from agents_live.obs import timeline

        identifier = self._definition("alpha")
        self.assertEqual(0, self._run(start, ["--name", "alpha"])[0])
        self.assertEqual(0, self._run(stop, ["--name", "alpha"])[0])

        with qlog.duckdb.connect(":memory:") as con:
            qlog.build_view(con, qlog.all_log_globs())
            rows = con.sql(
                "SELECT operation, target_agent FROM log WHERE agent_name = 'admin' "
                "AND " + qlog._agent_filter("alpha") + " ORDER BY ts").fetchall()
        self.assertEqual(
            [("agent-start", identifier), ("agent-stop", identifier)], rows)

        output = io.StringIO()
        with (
            mock.patch.object(timeline, "HOST_LOGS", paths.host_logs_dir()),
            mock.patch.object(sys, "argv", ["timeline.py", "alpha"]),
            mock.patch.dict(os.environ, {preflight.JSON_ENV_VAR: "1"}),
            contextlib.redirect_stdout(output),
        ):
            self.assertEqual(0, timeline.main())
        events = json.loads(output.getvalue())["events"]
        self.assertEqual(
            ["agent-start", "agent-stop"],
            [item["operation"] for item in events
             if item.get("target_agent") == identifier])


if __name__ == "__main__":
    unittest.main()
