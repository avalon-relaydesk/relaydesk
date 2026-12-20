"""Create or reopen a private worker directory with Windows PowerShell 5.1."""
import os
from pathlib import Path
import re
import subprocess


_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
$path = $env:RELAY_PAIR_PRIVATE_DIR
$stage = 30

function Test-OrdinaryDirectory([string]$name) {
    try { $attributes = [IO.File]::GetAttributes($name) }
    catch {
        $cause = $_.Exception.GetBaseException()
        if ($cause -is [IO.FileNotFoundException] -or $cause -is [IO.DirectoryNotFoundException]) {
            return $false
        }
        throw
    }
    if ($attributes -band [IO.FileAttributes]::ReparsePoint) { exit 23 }
    if (!($attributes -band [IO.FileAttributes]::Directory)) { exit 24 }
    return $true
}

function Get-PrivateAclError($acl) {
    if ($acl.GetOwner([Security.Principal.SecurityIdentifier]).Value -ne $userSid.Value) { return 20 }
    if (!$acl.AreAccessRulesProtected) { return 22 }
    $full = [Security.AccessControl.FileSystemRights]::FullControl
    $hasInheritableControl = $false
    foreach ($rule in $acl.GetAccessRules($true, $true, [Security.Principal.SecurityIdentifier])) {
        if ($rule.AccessControlType -eq 'Allow' -and $rule.IdentityReference.Value -ne $userSid.Value) { return 21 }
        if ($rule.AccessControlType -ne 'Allow') { return 25 }
        if (($rule.FileSystemRights -band $full) -eq $full -and
            ($rule.InheritanceFlags -band $inherit) -eq $inherit -and $rule.PropagationFlags -eq 'None') {
            $hasInheritableControl = $true
        }
    }
    if (!$hasInheritableControl) { return 25 }
    return 0
}

function Test-EmptyDirectory {
    $entries = [IO.Directory]::EnumerateFileSystemEntries($path).GetEnumerator()
    try { return !$entries.MoveNext() }
    finally { $entries.Dispose() }
}

try {
    $userSid = [Security.Principal.WindowsIdentity]::GetCurrent().User
    $inherit = [Security.AccessControl.InheritanceFlags]'ContainerInherit,ObjectInherit'
    $sections = [Security.AccessControl.AccessControlSections]'Access,Owner'
    $exists = Test-OrdinaryDirectory $path
    for ($parent = [IO.Directory]::GetParent($path); $null -ne $parent; $parent = $parent.Parent) {
        $null = Test-OrdinaryDirectory $parent.FullName
    }

    $private = [Security.AccessControl.DirectorySecurity]::new()
    $private.SetAccessRuleProtection($true, $false)
    $private.AddAccessRule([Security.AccessControl.FileSystemAccessRule]::new(
        $userSid, 'FullControl', $inherit, 'None', 'Allow'))
    if (!$exists) {
        $stage = 31
        $private.SetOwner($userSid)
        $null = [IO.Directory]::CreateDirectory($path, $private)
    }

    # CreateDirectory ignores the descriptor if another process created the path first.
    $stage = 33
    if (!(Test-OrdinaryDirectory $path)) { exit 26 }
    $problem = Get-PrivateAclError ([IO.Directory]::GetAccessControl($path, $sections))
    if ($problem -eq 0) { exit 0 }
    if (!$exists -or $problem -eq 20 -or !(Test-EmptyDirectory)) { exit $problem }

    # Earlier versions could leave an empty, current-user-owned directory. Change
    # its DACL alone; existing credentials and directories with other owners are never adopted.
    $stage = 32
    [IO.Directory]::SetAccessControl($path, $private)
    $stage = 33
    if (!(Test-OrdinaryDirectory $path) -or !(Test-EmptyDirectory)) { exit 26 }
    exit (Get-PrivateAclError ([IO.Directory]::GetAccessControl($path, $sections)))
} catch {
    [Console]::Out.WriteLine(('0x{0:X8}' -f $_.Exception.GetBaseException().HResult))
    exit $stage
}
"""

_ERRORS = {
    20: ("WINACL_OWNER", "目录归其他账户或组所有。首次配对且目录为空时，按 docs/cloud-windows-setup.md 另选设备目录"),
    21: ("WINACL_SHARED", "目录允许其他主体访问，请核对现有设备目录"),
    22: ("WINACL_INHERITED", "已有内容的目录正在继承上级权限，请核对现有设备目录"),
    23: ("WINACL_REPARSE", "路径包含重解析点，请使用本地普通目录"),
    24: ("WINACL_NOT_DIR", "路径中有普通文件，请核对目录位置"),
    25: ("WINACL_ACCESS", "目录缺少可传给文件和子目录的当前账户独占权限"),
    26: ("WINACL_CHANGED", "准备期间目录发生变化，请核对后重试"),
    30: ("WINACL_INSPECT", "Windows 无法检查目录路径或当前账户"),
    31: ("WINACL_CREATE", "Windows 无法创建当前账户独占的目录，请确认位于可写的 NTFS 卷"),
    32: ("WINACL_SET", "Windows 无法为当前账户的空目录设置独占权限"),
    33: ("WINACL_VERIFY", "Windows 无法读取并确认目录权限"),
}
_SHELL_ERROR = ("WINACL_POWERSHELL", "Windows PowerShell 权限检查程序无法正常运行")


def private_directory(path):
    # Do not resolve junctions before inspecting the original path components.
    env = dict(os.environ, RELAY_PAIR_PRIVATE_DIR=os.path.abspath(path))
    shell = Path(env.get("SystemRoot", r"C:\Windows")) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    try:
        result = subprocess.run(
            [str(shell), "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden", "-Command", _SCRIPT],
            env=env, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=30, check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.TimeoutExpired):
        raise ValueError(f"[{_SHELL_ERROR[0]}] {_SHELL_ERROR[1]}") from None
    if result.returncode:
        code, reason = _ERRORS.get(result.returncode, _SHELL_ERROR)
        detail = (result.stdout or b"").strip()
        suffix = f" ({detail.decode('ascii')})" if re.fullmatch(rb"0x[0-9A-F]{8}", detail) else ""
        raise ValueError(f"[{code}] {reason}{suffix}")
