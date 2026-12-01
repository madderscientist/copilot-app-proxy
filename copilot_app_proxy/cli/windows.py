"""Platform process queries, certificate trust, and UI automation (Windows and macOS)."""

from __future__ import annotations

import base64
import errno
import hashlib
import json
import os
import re
import signal
import ssl
import subprocess
import sys
import time
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class AppProcess:
    pid: int
    parent_pid: int
    path: Path | None


@contextmanager
def lifecycle_lock(local: Path) -> Generator[None, None, None]:
    local.mkdir(parents=True, exist_ok=True)
    with (local / "lifecycle.lock").open("a+b") as lock:
        lock.seek(0)
        if sys.platform == "win32":
            import msvcrt

            try:
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError as exc:
                if exc.errno not in (errno.EACCES, errno.EAGAIN):
                    raise
                raise RuntimeError(
                    "Another start or stop is in progress. Try again later."
                ) from exc
            # Windows releases the byte lock on close, even if the launcher exits unexpectedly.
            yield
        else:
            import fcntl

            try:
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK):
                    raise
                raise RuntimeError(
                    "Another start or stop is in progress. Try again later."
                ) from exc
            try:
                yield
            finally:
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


def is_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        try:
            exit_code = wintypes.DWORD()
            if kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return exit_code.value == 259  # STILL_ACTIVE
            return True
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    if sys.platform == "darwin":
        # A zombie child (not yet reaped by wait/poll) still answers kill(pid, 0) with 0.
        stat = subprocess.run(
            ["ps", "-o", "stat=", "-p", str(pid)],
            check=False,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
        )
        state = stat.stdout.strip()
        if not state or "Z" in state:
            return False
    return True


def find_copilot_executable() -> Path | None:
    """Locate the Copilot desktop executable in standard installation directories."""
    if sys.platform == "darwin":
        for candidate in (
            Path("/Applications/Copilot.app/Contents/MacOS/Copilot"),
            Path.home() / "Applications/Copilot.app/Contents/MacOS/Copilot",
        ):
            if candidate.is_file():
                return candidate
        return None

    for env_var, relative in (
        ("ProgramFiles(x86)", "Microsoft/Copilot/Application/copilotapp.exe"),
        ("ProgramFiles", "Microsoft/Copilot/Application/copilotapp.exe"),
        ("LocalAppData", "Microsoft/Copilot/Application/copilotapp.exe"),
        ("LocalAppData", "Programs/Microsoft Copilot/copilotapp.exe"),
    ):
        base = os.environ.get(env_var)
        if base and (path := Path(base) / relative).is_file():
            return path
    return None


def _powershell(command: str) -> str:
    result = subprocess.run(
        [
            "powershell.exe",
            "-NoProfile",
            "-NonInteractive",
            "-Command",
            "[Console]::OutputEncoding = [Text.Encoding]::UTF8; "
            "$ErrorActionPreference = 'Stop'; " + command,
        ],
        check=False,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=10,
    )
    if result.returncode:
        raise RuntimeError(result.stderr.strip() or "Windows system query failed.")
    return result.stdout.strip()


def _macos_user_processes() -> list[tuple[int, int, str]]:
    """Return (pid, ppid, command_line) for processes owned by the current user."""
    result = subprocess.run(
        ["ps", "-u", str(os.getuid()), "-o", "pid=,ppid=,args="],
        check=False,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=10,
    )
    if result.returncode:
        return []
    rows: list[tuple[int, int, str]] = []
    for line in result.stdout.splitlines():
        parts = line.strip().split(None, 2)
        if len(parts) < 3:
            continue
        try:
            rows.append((int(parts[0]), int(parts[1]), parts[2]))
        except ValueError:
            continue
    return rows


_MACOS_UNDOCKED_HOST_LABEL = "com.microsoft.copilot.undockedhost"
_MACOS_LAUNCHD_PROXY_VARS = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "http_proxy",
    "https_proxy",
    "NO_PROXY",
    "no_proxy",
    "NODE_EXTRA_CA_CERTS",
    "SSL_CERT_FILE",
)


def _macos_launchd_service_target() -> str:
    return f"gui/{os.getuid()}/{_MACOS_UNDOCKED_HOST_LABEL}"


def _macos_launchd_getenv(name: str) -> str | None:
    result = subprocess.run(
        ["launchctl", "getenv", name],
        check=False,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=5,
    )
    if result.returncode != 0:
        return None
    value = result.stdout.rstrip("\r\n")
    return value or None


def _macos_launchd_set_or_unset(name: str, value: str | None) -> None:
    cmd = ["launchctl", "setenv", name, value] if value is not None else ["launchctl", "unsetenv", name]
    subprocess.run(cmd, check=False, capture_output=True, timeout=5)


def restart_macos_copilot_host(
    *,
    proxy_url: str | None = None,
    ca_cert: Path | None = None,
    ca_bundle: Path | None = None,
) -> None:
    """Restart the launchd-managed CopilotAppHost with (or without) proxy env vars.

    On macOS, ``CopilotAppHost`` (``com.microsoft.copilot.undockedhost``) is a launchd
    XPC/LoginItem service that makes the actual ``llmapi`` requests and spawns the
    Copilot CLI engine. It does not inherit env vars from ``Copilot.app``; instead it
    inherits from the user's ``launchd`` session environment at spawn time.

    We temporarily set the proxy env vars in launchd only for the instant we kickstart
    ``CopilotAppHost``, then immediately restore the prior launchd environment so no
    other macOS app is affected.
    """
    if sys.platform != "darwin":
        return
    target = _MACOS_UNDOCKED_HOST_LABEL
    full_target = _macos_launchd_service_target()
    check = subprocess.run(
        ["launchctl", "print", full_target],
        check=False,
        capture_output=True,
        timeout=5,
    )
    if check.returncode != 0:
        # Service not registered on this machine.
        return

    if proxy_url is None:
        # Kickstart cleanly without proxy env so CopilotAppHost returns to direct networking.
        subprocess.run(
            ["launchctl", "kickstart", "-k", full_target],
            check=False,
            capture_output=True,
            timeout=10,
        )
        return

    previous = {name: _macos_launchd_getenv(name) for name in _MACOS_LAUNCHD_PROXY_VARS}
    desired: dict[str, str | None] = {
        "HTTP_PROXY": proxy_url,
        "HTTPS_PROXY": proxy_url,
        "http_proxy": proxy_url,
        "https_proxy": proxy_url,
        "NO_PROXY": "localhost,127.0.0.1,::1",
        "no_proxy": "localhost,127.0.0.1,::1",
        "NODE_EXTRA_CA_CERTS": str(ca_cert) if ca_cert and ca_cert.is_file() else None,
        "SSL_CERT_FILE": str(ca_bundle) if ca_bundle and ca_bundle.is_file() else None,
    }
    try:
        for name, value in desired.items():
            _macos_launchd_set_or_unset(name, value)
        # Kickstart restarts the launchd-managed host so it captures the temporary env.
        subprocess.run(
            ["launchctl", "kickstart", "-k", full_target],
            check=False,
            capture_output=True,
            timeout=10,
        )
        # Wait briefly until the new CopilotAppHost process has started and read its env.
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            if any(target in cmd or "CopilotAppHost" in cmd for _, _, cmd in _macos_user_processes()):
                time.sleep(0.3)
                break
            time.sleep(0.1)
    finally:
        for name, old_value in previous.items():
            _macos_launchd_set_or_unset(name, old_value)


def _is_macos_copilot_cmd(cmd: str) -> bool:
    return (
        "/Copilot.app/Contents/MacOS/Copilot" in cmd
        or "/Copilot.app/Contents/Frameworks/Microsoft Edge Framework.framework/" in cmd
    )


def copilot_processes() -> list[AppProcess]:
    if sys.platform == "darwin":
        apps: list[AppProcess] = []
        for pid, ppid, cmd in _macos_user_processes():
            if not _is_macos_copilot_cmd(cmd):
                continue
            exe: Path | None = None
            marker = "/Copilot.app/Contents/MacOS/Copilot"
            if (idx := cmd.find(marker)) != -1:
                candidate = Path(cmd[: idx + len(marker)])
                if candidate.is_file():
                    exe = candidate
            apps.append(AppProcess(pid, ppid, exe))
        return apps

    # Do not restart applications in another Windows logon session.
    output = _powershell(
        "$session = [Diagnostics.Process]::GetCurrentProcess().SessionId; "
        "ConvertTo-Json -Compress -InputObject @(Get-CimInstance Win32_Process "
        "-Filter \"Name = 'copilotapp.exe' AND SessionId = $session\" | "
        "Select-Object ProcessId,ParentProcessId,ExecutablePath)"
    )
    return [
        AppProcess(
            row["ProcessId"],
            row["ParentProcessId"],
            Path(row["ExecutablePath"]) if row["ExecutablePath"] else None,
        )
        for row in json.loads(output)
    ]


def process_commands(pids: list[int]) -> dict[int, str]:
    if not pids:
        return {}
    if sys.platform == "darwin":
        wanted = set(pids)
        return {pid: cmd for pid, _, cmd in _macos_user_processes() if pid in wanted}

    query = " OR ".join(f"ProcessId = {pid:d}" for pid in pids)
    output = _powershell(
        f"ConvertTo-Json -Compress -InputObject @(Get-CimInstance Win32_Process -Filter '{query}' "
        "| Select-Object ProcessId,CommandLine)"
    )
    return {row["ProcessId"]: row["CommandLine"] or "" for row in json.loads(output)}


def _ca_path(thumbprint: str) -> str:
    if not re.fullmatch(r"[a-fA-F0-9]{40}", thumbprint):
        raise ValueError("Invalid temporary CA thumbprint.")
    return rf"Cert:\CurrentUser\Root\{thumbprint}"


def _macos_login_keychain() -> Path:
    return Path.home() / "Library" / "Keychains" / "login.keychain-db"


def _macos_ca_in_keychain(thumbprint: str) -> bool:
    if not re.fullmatch(r"[a-fA-F0-9]{40}", thumbprint):
        raise ValueError("Invalid temporary CA thumbprint.")
    target = thumbprint.upper()
    result = subprocess.run(
        ["security", "find-certificate", "-a", "-Z", str(_macos_login_keychain())],
        check=False,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=10,
    )
    if result.returncode != 0:
        return False
    return f"SHA-1 HASH: {target}" in result.stdout.upper()


def ca_is_trusted(thumbprint: str) -> bool:
    if sys.platform == "darwin":
        return _macos_ca_in_keychain(thumbprint)
    return _powershell(f"Test-Path -LiteralPath '{_ca_path(thumbprint)}'") == "True"


def ca_thumbprint(cert: Path) -> str:
    data = cert.read_bytes()
    if data.lstrip().startswith(b"-----BEGIN CERTIFICATE-----"):
        data = ssl.PEM_cert_to_DER_cert(data.decode("ascii"))
    # SHA-1 is the certificate store's identifier, not a signature check.
    return hashlib.sha1(data, usedforsecurity=False).hexdigest().upper()


def trust_ca(cert: Path, thumbprint: str) -> None:
    if sys.platform == "darwin":
        if not ca_is_trusted(thumbprint):
            subprocess.run(
                [
                    "security",
                    "add-trusted-cert",
                    "-r",
                    "trustRoot",
                    "-k",
                    str(_macos_login_keychain()),
                    str(cert),
                ],
                check=True,
            )
            if not ca_is_trusted(thumbprint):
                raise RuntimeError("Temporary CA was not trusted in the login keychain.")
        return

    if not ca_is_trusted(thumbprint):
        subprocess.run(["certutil.exe", "-user", "-addstore", "Root", str(cert)], check=True)
        if not ca_is_trusted(thumbprint):
            raise RuntimeError("Temporary CA was not trusted in the current user's store.")


def build_ca_bundle(cert: Path, bundle_path: Path) -> Path:
    """Create a PEM CA bundle combining macOS system roots and the temporary mitmproxy CA."""
    system_roots = subprocess.run(
        [
            "security",
            "find-certificate",
            "-a",
            "-p",
            "/System/Library/Keychains/SystemRootCertificates.keychain",
        ],
        check=False,
        capture_output=True,
        timeout=15,
    )
    parts: list[bytes] = []
    if system_roots.returncode == 0 and system_roots.stdout:
        parts.append(system_roots.stdout)
    else:
        try:
            import certifi

            parts.append(Path(certifi.where()).read_bytes())
        except (ImportError, OSError):
            pass
    parts.append(b"\n")
    parts.append(cert.read_bytes())
    bundle_path.parent.mkdir(parents=True, exist_ok=True)
    bundle_path.write_bytes(b"".join(parts))
    return bundle_path


def kill_process_tree(pid: int) -> None:
    """Terminate ``pid`` and its descendant processes."""
    if sys.platform == "win32":
        result = subprocess.run(
            ["taskkill.exe", "/PID", str(pid), "/T", "/F"],
            check=False,
            capture_output=True,
            timeout=10,
        )
        if result.returncode and is_pid_alive(pid):
            raise RuntimeError(f"Could not stop process {pid}.")
        return

    # Collect descendants first so children don't get orphaned before signalling.
    rows = _macos_user_processes()
    children_map: dict[int, list[int]] = {}
    for child_pid, ppid, _ in rows:
        children_map.setdefault(ppid, []).append(child_pid)

    targets: list[int] = []
    stack = [pid]
    seen: set[int] = set()
    while stack:
        current = stack.pop()
        if current in seen or current <= 0:
            continue
        seen.add(current)
        targets.append(current)
        stack.extend(children_map.get(current, ()))

    for target in reversed(targets):
        try:
            os.kill(target, signal.SIGTERM)
        except ProcessLookupError:
            pass
        except PermissionError:
            pass

    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline and any(is_pid_alive(t) for t in targets):
        time.sleep(0.1)

    for target in reversed(targets):
        if is_pid_alive(target):
            try:
                os.kill(target, signal.SIGKILL)
            except ProcessLookupError:
                pass
            except PermissionError:
                pass

    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline and is_pid_alive(pid):
        time.sleep(0.05)

    if is_pid_alive(pid):
        raise RuntimeError(f"Could not stop process {pid}.")


_SELECT_CODE_TAB = r"""
Add-Type -AssemblyName UIAutomationClient, UIAutomationTypes
$ae = [Windows.Automation.AutomationElement]
$tabCondition = New-Object Windows.Automation.AndCondition(
    (New-Object Windows.Automation.PropertyCondition($ae::ControlTypeProperty,
        [Windows.Automation.ControlType]::TabItem)),
    (New-Object Windows.Automation.PropertyCondition($ae::NameProperty, 'Code')))
$session = [Diagnostics.Process]::GetCurrentProcess().SessionId
$deadline = (Get-Date).AddSeconds(__TIMEOUT__)
while ((Get-Date) -lt $deadline) {
    foreach ($p in Get-Process copilotapp -ErrorAction SilentlyContinue) {
        if ($p.SessionId -ne $session -or $p.MainWindowHandle -eq [IntPtr]::Zero) { continue }
        try {
            $tab = $ae::FromHandle($p.MainWindowHandle).FindFirst(
                [Windows.Automation.TreeScope]::Descendants, $tabCondition)
            if ($tab) {
                $tab.GetCurrentPattern([Windows.Automation.SelectionItemPattern]::Pattern).Select()
                'selected'; exit 0
            }
        } catch { }
    }
    Start-Sleep -Milliseconds 500
}
exit 1
"""

_MACOS_SELECT_CODE_TAB = r"""
on findAndClickCode(elem)
    tell application "System Events"
        try
            set r to role of elem
            set t to ""
            set d to ""
            set n to ""
            try
                set t to title of elem
            end try
            try
                set d to description of elem
            end try
            try
                set n to name of elem
            end try
            if (r is "AXRadioButton" or r is "AXButton" or r is "AXTab" or r is "AXLink" or r is "AXMenuItem") and (t is "Code" or d is "Code" or n is "Code" or t is "代码" or d is "代码" or n is "代码") then
                try
                    click elem
                on error
                    perform action "AXPress" of elem
                end try
                return true
            end if
        end try
        try
            set kids to UI elements of elem
            repeat with k in kids
                if my findAndClickCode(k) then
                    return true
                end if
            end repeat
        end try
    end tell
    return false
end findAndClickCode

tell application "System Events"
    set matched to every process whose bundle identifier is "com.microsoft.m365copilot"
    if (count of matched) is 0 then
        return "no_process"
    end if
    set proc to item 1 of matched
    if (count of windows of proc) is 0 then
        return "no_window"
    end if
    repeat with w in windows of proc
        if my findAndClickCode(w) then
            return "selected"
        end if
    end repeat
end tell
return "not_found"
"""


def select_code_tab(timeout: int = 60) -> bool:
    """Select Copilot App's Code tab through UI Automation / Accessibility once ready."""
    if sys.platform == "darwin":
        deadline = time.monotonic() + min(timeout, 25)
        while time.monotonic() < deadline:
            try:
                result = subprocess.run(
                    ["osascript", "-e", _MACOS_SELECT_CODE_TAB],
                    check=False,
                    capture_output=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=5,
                )
            except subprocess.TimeoutExpired:
                # Accessibility permission dialog or slow AX tree; don't hang startup.
                return False
            stdout = result.stdout.strip()
            stderr = result.stderr.strip()
            if result.returncode == 0 and stdout == "selected":
                return True
            if "not allowed assistive access" in stderr.lower() or "1002" in stderr:
                return False
            time.sleep(1.0)
        return False

    script = _SELECT_CODE_TAB.replace("__TIMEOUT__", str(int(timeout)))
    encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
    result = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
        check=False,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout + 30,
    )
    return result.returncode == 0 and "selected" in result.stdout


def remove_ca(thumbprint: str) -> None:
    if sys.platform == "darwin":
        if ca_is_trusted(thumbprint):
            subprocess.run(
                [
                    "security",
                    "delete-certificate",
                    "-Z",
                    thumbprint.upper(),
                    str(_macos_login_keychain()),
                ],
                check=True,
            )
            if ca_is_trusted(thumbprint):
                raise RuntimeError("Temporary CA is still present in the login keychain.")
        return

    # PowerShell's certificate provider refuses user-root deletions when UI is
    # not allowed; certutil shows the Windows confirmation prompt instead.
    if ca_is_trusted(thumbprint):
        subprocess.run(["certutil.exe", "-user", "-delstore", "Root", thumbprint], check=True)
        if ca_is_trusted(thumbprint):
            raise RuntimeError("Temporary CA is still trusted in the current user's store.")
