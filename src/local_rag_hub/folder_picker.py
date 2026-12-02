"""Local-only Windows folder picker and persistent allowed-root management."""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from typing import Optional, Tuple

_ENV_KEY = "LRH_ALLOWED_ROOTS"
_WRITE_LOCK = threading.Lock()


class FolderPickerError(RuntimeError):
    """Raised when the native picker cannot be displayed safely."""


def pick_windows_folder(initial: Optional[str] = None, timeout: int = 600) -> Optional[str]:
    """Open a native Windows folder dialog. Return None when the user cancels."""
    if sys.platform != "win32":
        raise FolderPickerError("Windows folder picker is available only on Windows")
    try:
        import ctypes
        from ctypes import wintypes
        process_session = wintypes.DWORD()
        current_pid = os.getpid()
        if (not ctypes.windll.kernel32.ProcessIdToSessionId(current_pid, ctypes.byref(process_session))
                or process_session.value == 0):
            raise FolderPickerError(
                "Windows 서비스(Session 0) 모드에서는 사용자 화면에 폴더 선택창을 열 수 없습니다. "
                "로그인 시 자동 시작 모드로 실행하거나 도움말의 고급 설정을 사용하세요."
            )
    except FolderPickerError:
        raise
    except (AttributeError, OSError) as exc:
        raise FolderPickerError("현재 Windows 사용자 세션을 확인할 수 없습니다.") from exc

    script = r"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing
$dialog = New-Object System.Windows.Forms.FolderBrowserDialog
$dialog.Description = 'Local RAG Hub에서 읽을 폴더를 선택하세요.'
$dialog.ShowNewFolderButton = $true
if ($env:LRH_PICK_INITIAL -and [System.IO.Directory]::Exists($env:LRH_PICK_INITIAL)) {
  $dialog.SelectedPath = $env:LRH_PICK_INITIAL
}
$owner = New-Object System.Windows.Forms.Form
$owner.Text = 'Local RAG Hub 폴더 선택'
$owner.TopMost = $true
$owner.ShowInTaskbar = $false
$owner.StartPosition = 'CenterScreen'
$owner.Size = New-Object System.Drawing.Size(1, 1)
$owner.Opacity = 0
$owner.Show()
try {
  $result = $dialog.ShowDialog($owner)
  if ($result -eq [System.Windows.Forms.DialogResult]::OK) {
    [Console]::Out.Write($dialog.SelectedPath)
  }
} finally {
  $dialog.Dispose()
  $owner.Close()
  $owner.Dispose()
}
"""
    env = os.environ.copy()
    env["LRH_PICK_INITIAL"] = str(initial or "")
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        result = subprocess.run(
            ["powershell.exe", "-NoLogo", "-NoProfile", "-NonInteractive", "-STA", "-Command", script],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            timeout=timeout,
            creationflags=flags,
        )
    except subprocess.TimeoutExpired as exc:
        raise FolderPickerError("폴더 선택 시간이 초과되었습니다. 다시 시도하세요.") from exc
    except OSError as exc:
        raise FolderPickerError("Windows 폴더 선택창을 열 수 없습니다.") from exc
    if result.returncode:
        raise FolderPickerError("Windows 폴더 선택창 실행에 실패했습니다.")
    selected = result.stdout.strip()
    return selected or None


def _normal(path: Path) -> str:
    return os.path.normcase(os.path.realpath(str(path)))


def _serialize_roots(roots) -> str:
    # The deployed application runs on Windows, where ';' is the path-list separator.
    separator = ";" if sys.platform == "win32" else os.pathsep
    return separator.join(str(path) for path in roots)


def _write_env_value(path: Path, key: str, value: str) -> None:
    """Update one .env key atomically while retaining unrelated lines and comments."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = path.read_text(encoding="utf-8").splitlines() if path.is_file() else []
    replacement = f"{key}={value}"
    output = []
    replaced = False
    for line in lines:
        stripped = line.strip()
        if not stripped.startswith("#") and "=" in stripped and stripped.split("=", 1)[0].strip() == key:
            if not replaced:
                output.append(replacement)
                replaced = True
            continue
        output.append(line)
    if not replaced:
        if output and output[-1].strip():
            output.append("")
        output.append(replacement)
    content = "\n".join(output) + "\n"
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", newline="\n", delete=False,
                                     dir=path.parent, prefix=path.name + ".", suffix=".tmp") as handle:
        handle.write(content)
        temp_path = Path(handle.name)
    try:
        os.replace(temp_path, path)
    finally:
        if temp_path.exists():
            temp_path.unlink(missing_ok=True)


def register_allowed_root(settings, env_path: Path, selected: str) -> Tuple[Path, bool]:
    """Validate, activate and persist a user-selected directory."""
    raw = str(selected or "").strip()
    if not raw:
        raise ValueError("선택한 폴더 경로가 비어 있습니다.")
    if not os.path.isdir(raw):
        raise ValueError("선택한 경로가 존재하는 폴더가 아닙니다.")
    resolved = Path(os.path.realpath(raw))
    with _WRITE_LOCK:
        existing = {_normal(Path(root)) for root in settings.allowed_roots}
        added = _normal(resolved) not in existing
        if added:
            settings.allowed_roots.append(resolved)
        _write_env_value(Path(env_path), _ENV_KEY, _serialize_roots(settings.allowed_roots))
    return resolved, added
