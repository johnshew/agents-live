"""Native, windowless Layer 1 recovery effects."""
from __future__ import annotations

import os
import re
import shutil
import socket
import subprocess
import sys
import xml.etree.ElementTree as ET
from hashlib import sha256
from pathlib import Path, PureWindowsPath

from . import system
from .hidden import CREATE_NO_WINDOW


def supported() -> bool:
    return sys.platform == "win32"


def host_tag() -> str:
    return "host-" + sha256(socket.gethostname().strip().lower().encode("utf-8")).hexdigest()[:8]


def run_hidden(argv: list[str], **kwargs) -> subprocess.CompletedProcess:
    flags = {"creationflags": CREATE_NO_WINDOW} if supported() else {}
    return subprocess.run(
        argv, capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=15, check=False, **flags, **kwargs)


def toast(names: list[str]) -> None:
    if not supported():
        raise OSError("desktop recovery toasts require Windows")
    notification = ET.Element("toast")
    binding = ET.SubElement(
        ET.SubElement(notification, "visual"), "binding", {"template": "ToastGeneric"})
    ET.SubElement(binding, "text").text = "Agents Live: coordinator attention needed"
    ET.SubElement(binding, "text").text = ", ".join(names)
    xml = ET.tostring(notification, encoding="unicode").replace("'", "''")
    script = (
        "$ErrorActionPreference='Stop'; "
        "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, "
        "ContentType=WindowsRuntime] > $null; "
        "[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, "
        "ContentType=WindowsRuntime] > $null; "
        f"$xml=New-Object Windows.Data.Xml.Dom.XmlDocument; $xml.LoadXml('{xml}'); "
        "$toast=[Windows.UI.Notifications.ToastNotification]::new($xml); "
        "[Windows.UI.Notifications.ToastNotificationManager]::"
        "CreateToastNotifier('Microsoft.Windows.PowerShell').Show($toast)"
    )
    result = run_hidden(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script])
    if result.returncode:
        raise OSError(result.stderr.strip() or "desktop toast failed")


def reopen(repo: dict, command: str) -> None:
    argv = [command, *repo["vscode_args"], str(repo["path"])]
    env = os.environ.copy()
    if supported():
        executable = Path(shutil.which(command) or command)
        if executable.suffix.lower() in (".cmd", ".bat"):
            # Run the standard VS Code CLI without cmd.exe re-parsing paths.
            installation = executable.parent.parent
            image = installation / (
                "Code - Insiders.exe" if executable.stem.lower() == "code-insiders" else "Code.exe")
            candidates = []
            shim = executable.read_text(encoding="utf-8-sig")
            for match in re.finditer(r'"%~dp0([^"\r\n]*cli\.js)"', shim, re.IGNORECASE):
                candidate = executable.parent.joinpath(*PureWindowsPath(match.group(1)).parts).resolve()
                if candidate.is_relative_to(installation.resolve()):
                    candidates.append(candidate)
            candidates.append(installation / "resources" / "app" / "out" / "cli.js")
            script = next((candidate for candidate in candidates if candidate.is_file()), None)
            if not image.is_file() or script is None:
                raise OSError("vscode_command batch shim has no native VS Code CLI; configure its executable")
            env["ELECTRON_RUN_AS_NODE"] = "1"
            argv = [str(image), str(script), *argv[1:]]
    system.spawn_detached(argv, env=env)
