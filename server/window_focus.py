"""Bring a Windows desktop app (Codex, Claude Desktop, Cursor...) to the front from WSL or Windows.

Used instead of `claude attach` in a terminal when the user works in a desktop app. The window is
found by process name (and optionally a title fragment) and activated through PowerShell.
"""
import os
import re
import shutil
import subprocess

POWERSHELL_FALLBACK = "/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe"
SAFE = re.compile(r"^[A-Za-z0-9_. -]{1,64}$")
SCRIPT = r"""
$p = Get-Process -Name '{process}' -ErrorAction SilentlyContinue |
  Where-Object {{ $_.MainWindowHandle -ne 0 -and $_.MainWindowTitle -like '*{title}*' }} | Select-Object -First 1
if (-not $p) {{ exit 3 }}
Add-Type -Name W -Namespace N -MemberDefinition '[DllImport("user32.dll")] public static extern bool ShowWindow(IntPtr h, int c); [DllImport("user32.dll")] public static extern bool IsIconic(IntPtr h);'
if ([N.W]::IsIconic($p.MainWindowHandle)) {{ [void][N.W]::ShowWindow($p.MainWindowHandle, 9) }}
[void](New-Object -ComObject WScript.Shell).AppActivate($p.Id)
"""


def powershell_path():
    if os.name == "nt":
        return "powershell"
    return shutil.which("powershell.exe") or (POWERSHELL_FALLBACK if os.path.exists(POWERSHELL_FALLBACK) else None)


def focus_window(settings):
    """Return (http_status, message). settings: {"process": "ChatGPT", "title": "optional fragment"}."""
    process, title = settings.get("process", ""), settings.get("title", "")
    if not SAFE.match(process) or (title and not SAFE.match(title)):
        return 400, "invalid focus settings (process/title: letters, digits, space, . _ -)"
    shell = powershell_path()
    if not shell:
        return 501, "powershell.exe not reachable; focus needs Windows or WSL with interop"
    script = SCRIPT.format(process=process, title=title)
    try:
        result = subprocess.run([shell, "-NoProfile", "-NonInteractive", "-Command", script],
                                capture_output=True, text=True, timeout=10)
    except (subprocess.SubprocessError, OSError) as err:
        return 500, f"could not run powershell: {err}"
    if result.returncode == 3:
        return 404, f"no window found for process '{process}' (is the app open?)"
    return (200, "ok") if result.returncode == 0 else (500, "focus failed")
