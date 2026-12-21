"""Reproducible builder for the Portable Full Windows Avalon v3.5 bundle.

Produces `Avalon-Windows-Portable-v3.5.4.zip` containing:
- Complete `desk/`, `saber_agent/`, `web/`, `assets/`, `fixtures/` (zero secrets!)
- `Install-Avalon.ps1`: idempotent one-click Windows installer (Python/.venv/.saber-venv
  bootstrap, Saber form assignment, boot-time CLI auto-discovery, optional Hub pairing,
  crash-resilient Task Scheduler with 15s delay + RestartCount=999 + 5m watchdog,
  Edge/Chrome `--app` Desktop & Start Menu shortcuts, prints local Windows owner token).
- `Avalon-Status.ps1`, `Avalon-Repair.ps1`, `Start-Avalon.cmd`, `README-Windows.md`.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import importlib.util
from io import BytesIO
import json
import math
import os
from pathlib import Path
import re
import struct
import sys
from typing import Any
from urllib.parse import urlsplit
import zipfile
import zlib

from .fs_compat import atomic_replace, private_tempdir
from .member_registry import BUILTIN_PRESETS, FORM_ID_RE, VISUAL_PRESETS, MemberRegistry, get_max_federated_nodes
from .node_federation import SABER_FORMS, normalize_form_id, normalize_node_id, resolve_form_metadata
from .public_text import PRIVATE_MATERIAL
from .store import Fault

ROOT = Path(__file__).resolve().parents[1]
BUNDLE_VERSION = "3.5.4"
UTF8_BOM = b"\xef\xbb\xbf"

EXCLUDED_DIRS = frozenset({
    ".relay",
    ".venv",
    ".mcp-venv",
    ".saber-venv",
    ".git",
    ".agents",
    ".release-private",
    ".agent-mailboxes",
    "__pycache__",
    "node_modules",
    "target",
    "tokens",
    "private",
})

EXCLUDED_FILES = frozenset({
    "identities.json",
    "endpoint.json",
    "credentials.json",
    "secrets.json",
    "feishu.json",
    "mobile.json",
    "hub-link.json",
    ".env",
})

EXCLUDED_SUFFIX_RE = re.compile(
    r"\.(?:pyc|pyo|sqlite\w*|db|key|pem|p12|pfx|token|zip|bundle|log|jsonl|ndjson)$",
    re.I,
)

SECRET_CONTENT_RE = re.compile(
    r"-----BEGIN (?:RSA |EC |OPENSSH |DSA |ENCRYPTED )?PRIVATE KEY-----"
    r"|\b(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{65,}|sk-[A-Za-z0-9_-]{24,}|AKIA[A-Z0-9]{16})\b"
)

SABER_REQUIREMENTS = (
    "# Optional legacy ADK SDKs. Native-Lite does not import these packages.\n"
    "google-adk>=2.16.0\n"
    "a2a-sdk>=1.4.0\n"
    "google-genai>=3.7.0\n"
    "starlette>=1.10.0\n"
    "uvicorn>=0.55.0\n"
    "sse-starlette>=3.7.1\n"
    "httpx>=0.29.0\n"
    "openai>=3.65.0\n"
    "pydantic>=2.14.0\n"
    "mcp>=2.3.0\n"
    "cryptography>=42.0.0\n"
    "pynacl>=1.5.0\n"
    "typing-extensions>=4.12.0\n"
)


def _is_excluded_path(rel_path: Path) -> bool:
    parts = rel_path.parts
    if any(p in EXCLUDED_DIRS for p in parts):
        return True
    name = rel_path.name
    if name in EXCLUDED_FILES or name.startswith("备注-"):
        return True
    if name.startswith(".env") and name != ".env.example":
        return True
    if EXCLUDED_SUFFIX_RE.search(name):
        return True
    return False


def _collect_source_files(root: Path) -> dict[str, bytes]:
    """Collect clean runtime source trees (`desk/`, `saber_agent/`, `web/`, `assets/`, `fixtures/`)."""
    collected: dict[str, bytes] = {}

    # 1. desk/ Python modules + owner_snapshot.html
    desk_dir = root / "desk"
    if not desk_dir.is_dir():
        raise FileNotFoundError(f"Missing desk/ directory under {root}")
    for path in sorted(desk_dir.rglob("*")):
        if not path.is_file() or path.is_symlink():
            continue
        rel = path.relative_to(root)
        if _is_excluded_path(rel):
            continue
        if path.suffix.lower() not in {".py", ".html"}:
            continue
        collected[rel.as_posix()] = path.read_bytes()

    # 2. saber_agent/ Python modules
    saber_dir = root / "saber_agent"
    if saber_dir.is_dir():
        for path in sorted(saber_dir.rglob("*.py")):
            if not path.is_file() or path.is_symlink():
                continue
            rel = path.relative_to(root)
            if _is_excluded_path(rel):
                continue
            collected[rel.as_posix()] = path.read_bytes()

    # 3. web/, assets/brand/avalon/, fixtures/
    for tree in ("web", "assets/brand/avalon", "fixtures"):
        base = root / tree
        if not base.is_dir():
            continue
        for path in sorted(base.rglob("*")):
            if not path.is_file() or path.is_symlink():
                continue
            rel = path.relative_to(root)
            if _is_excluded_path(rel):
                continue
            collected[rel.as_posix()] = path.read_bytes()

    # 4. Optional requirement manifests, SHA-256 lockfiles, isolated service entry, and root legal notices
    for req_file in (
        "requirements-binding.txt",
        "requirements-binding.lock",
        "requirements-saber.lock",
        "requirements-release.lock",
        "requirements-feishu.txt",
        "LICENSE",
        "TRADEMARKS.md",
        "NOTICE",
    ):
        p = root / req_file
        if p.is_file() and not p.is_symlink():
            collected[req_file] = p.read_bytes()
    entry_script = root / "desktop" / "relay_service_entry.py"
    if entry_script.is_file() and not entry_script.is_symlink():
        collected["desktop/relay_service_entry.py"] = entry_script.read_bytes()
    saber_req_file = root / "requirements-saber.txt"
    if saber_req_file.is_file() and not saber_req_file.is_symlink():
        collected["requirements-saber.txt"] = saber_req_file.read_bytes()
    else:
        collected["requirements-saber.txt"] = SABER_REQUIREMENTS.encode("utf-8")
    return collected


_PS_HUB_FORBIDDEN_RE = re.compile(r"""[\s'"`;$\x00-\x1f\x7f]""")


def escape_ps_single_quoted(value: str, label: str = "PowerShell 参数") -> str:
    """Escape a string for safe embedding inside a PowerShell single-quoted literal."""
    text = str(value or "")
    if any(ch in text for ch in ("\r", "\n", "\x00")):
        raise ValueError(f"{label} 不得包含换行或空字符")
    return text.replace("'", "''")


def _validate_default_node_id(raw: str) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    try:
        return normalize_node_id(text)
    except Fault as exc:
        raise ValueError(str(exc)) from None


def _validate_default_hub_url(raw: str) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    if _PS_HUB_FORBIDDEN_RE.search(text):
        raise ValueError("default_hub_url 包含非法字符、引号或空白")
    parsed = urlsplit(text)
    if (
        parsed.scheme.lower() not in {"http", "https"}
        or not parsed.netloc
        or parsed.username
        or parsed.password
        or parsed.fragment
    ):
        raise ValueError("default_hub_url 须为有效的 http/https 地址")
    return text


def render_install_ps1(*, default_form: str = "traveler", default_hub_url: str = "", default_node_id: str = "") -> bytes:
    """Render UTF-8 BOM PowerShell 5.1/7+ idempotent installer script."""
    try:
        clean_form = normalize_form_id(default_form, default="traveler")
    except Fault as exc:
        raise ValueError(str(exc)) from None
    clean_node_id = _validate_default_node_id(default_node_id)
    clean_hub_url = _validate_default_hub_url(default_hub_url)
    ps_form = escape_ps_single_quoted(clean_form, "default_form")
    ps_node_id = escape_ps_single_quoted(clean_node_id, "default_node_id")
    ps_hub_url = escape_ps_single_quoted(clean_hub_url, "default_hub_url")

    script = f"""<#
.SYNOPSIS
    Avalon v{BUNDLE_VERSION} Windows 一键安装与常驻自启脚本（幂等，可重复运行）
.DESCRIPTION
    1. 检测本机 Python 3.12+ 并自动初始化隔离虚拟环境（.venv / .saber-venv）。
    2. 为当前 Windows 账户初始化独占权限的 .relay 状态目录与本地 Saber 身份。
    3. 自动只读扫描本机已安装的 CLI Agent（codex / claude / agy / hermes 等），绝不改写外部配置文件。
    4. 注册抗崩溃、抗重启的 Windows 计划任务（开机/登录延迟 15 秒 + 崩溃 1 分钟重启最多 999 次 + 每 5 分钟巡检看门狗）。
    5. 可选绑定中枢 Hub（零入站端口纯出站模式，兼容 Tailscale 100.x 与家庭局域网 HTTPS）。
    6. 创建桌面与开始菜单 Edge/Chrome 应用窗口快捷方式，并打印本机网页登录令牌。
#>
param(
    [string]$Form = '{ps_form}',
    [string]$NodeId = '{ps_node_id}',
    [string]$NodeName = '',
    [string]$RoleTitle = '',
    [string]$PersonaPrompt = '',
    [string]$VisualPreset = '',
    [string]$PersonaJson = '',
    [string]$HubUrl = '{ps_hub_url}',
    [string]$PairCode = '',
    [string]$PairActor = '',
    [string]$CaFile = '',
    [int]$Port = 8765,
    [int]$SaberPort = 8779,
    [int]$McpPort = 8775,
    [switch]$AtStartup,
    [switch]$SkipSaberVenv,
    [switch]$NoShortcut
)

$ErrorActionPreference = 'Stop'
$utf8 = [Text.UTF8Encoding]::new($false)
$OutputEncoding = $utf8
try {{
    [Console]::InputEncoding = $utf8
    [Console]::OutputEncoding = $utf8
}} catch {{ }}

$Form = $Form.Trim().ToLower()
if ($Form -cnotmatch '^[a-z][a-z0-9_-]{{1,31}}$') {{
    throw "无效的 Saber 形态标识 '$Form'（须为 2-32 位小写字母开头，仅含小写字母、数字、下划线或连字符；内置预设：knight, scholar, traveler, explorer, poet）"
}}
if ($NodeId) {{
    $NodeId = $NodeId.Trim().ToLower()
    if ($NodeId -cnotmatch '^[a-z0-9][a-z0-9._-]{{1,47}}$') {{
        throw "无效的节点标识 '$NodeId'（须为 2-48 位小写字母、数字、点、下划线或连字符）"
    }}
}}
if ($HubUrl) {{
    $HubUrl = $HubUrl.Trim()
    if ($HubUrl -notmatch '^https?://[^\\s''"`;$]+$') {{
        throw "无效的中枢 Hub 地址 '$HubUrl'（须为有效的 http/https 地址且不含空白或引号）"
    }}
}}
if ($VisualPreset) {{
    $VisualPreset = $VisualPreset.Trim().ToLower()
    if ($VisualPreset -notin @('knight','scholar','traveler','explorer','poet')) {{
        throw "无效的视觉预设 '$VisualPreset'（须为 knight, scholar, traveler, explorer, poet 之一）"
    }}
}}

$InstallDir = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $InstallDir

function Write-Step([string]$msg) {{
    Write-Host "[Avalon v{BUNDLE_VERSION}] $msg" -ForegroundColor Cyan
}}

function Resolve-HostPython {{
    $pyLauncher = Get-Command py.exe -ErrorAction SilentlyContinue
    if ($pyLauncher) {{
        foreach ($ver in @('-3.13', '-3.12', '-3')) {{
            try {{
                $out = & $pyLauncher.Source $ver -c "import sys; print(sys.executable); assert sys.version_info >= (3, 12)" 2>$null
                if ($LASTEXITCODE -eq 0 -and $out) {{
                    return ($out | Select-Object -First 1).Trim()
                }}
            }} catch {{ }}
        }}
    }}
    foreach ($cmd in @('python.exe', 'python')) {{
        $found = Get-Command $cmd -ErrorAction SilentlyContinue
        if ($found -and $found.Source -notlike '*WindowsApps\\python*.exe') {{
            try {{
                $out = & $found.Source -c "import sys; print(sys.executable); assert sys.version_info >= (3, 12)" 2>$null
                if ($LASTEXITCODE -eq 0 -and $out) {{
                    return ($out | Select-Object -First 1).Trim()
                }}
            }} catch {{ }}
        }}
    }}
    return $null
}}

$HostPython = Resolve-HostPython
if (-not $HostPython) {{
    Write-Host "未检测到 Python 3.12+。请先执行以下命令安装 Python 3.12 后重试：" -ForegroundColor Yellow
    Write-Host "  winget install -e --id Python.Python.3.12 --scope user" -ForegroundColor White
    exit 1
}}
Write-Step "检测到 Python：$HostPython"

if (-not $NodeId) {{
    $cleanHost = ($env:COMPUTERNAME -replace '[^a-zA-Z0-9-]+', '-').ToLower().Trim('-')
    if (-not $cleanHost) {{ $cleanHost = 'windows' }}
    $NodeId = "$cleanHost-$Form"
}}

$StateDir = Join-Path $InstallDir '.relay'
$VenvDir = Join-Path $InstallDir '.venv'
$VenvPy = Join-Path $VenvDir 'Scripts\\python.exe'
$VenvPyW = Join-Path $VenvDir 'Scripts\\pythonw.exe'

if (-not (Test-Path $VenvPy)) {{
    Write-Step "创建隔离运行环境 .venv ..."
    & $HostPython -m venv $VenvDir
}}

Write-Step "安装基础安全依赖（SHA-256 哈希锁死 cryptography / PyNaCl，用于 Ed25519 账本回执签名）..."
try {{
    $BindingLock = Join-Path $InstallDir 'requirements-binding.lock'
    if (Test-Path $BindingLock) {{
        & $VenvPy -m pip install --disable-pip-version-check --quiet --require-hashes --only-binary=:all: -r $BindingLock
    }} else {{
        throw "缺少哈希锁文件 requirements-binding.lock，拒绝无哈希安装"
    }}
}} catch {{
    Write-Warning "安装 cryptography 失败（若离线可忽略，基础中继仍可正常运行）：$_"
}}

# requirements-saber.lock ships for reproducible, optional legacy SDK installs only.
# Native-Lite uses the relay interpreter. Preserve the old opt-out flag,
# without downloading unused SDKs or creating a second environment.
$SaberPy = $VenvPy
$EnableSaber = -not $SkipSaberVenv
if ($EnableSaber) {{
    & $SaberPy -X utf8 -c "from saber_agent.agent import default_runtime_mode; from saber_agent.daemon import SaberDaemonServer; assert default_runtime_mode() == 'native-lite'"
    if ($LASTEXITCODE -ne 0) {{ throw "Saber Native-Lite 运行环境检查失败，请先核对文件完整性。" }}
    Write-Step "Saber Native-Lite 已就绪（形态 $Form · 节点 $NodeId）"
}}

Write-Step "初始化本机私有状态目录 .relay（当前账户独占 NTFS ACL）..."
& $VenvPy -X utf8 -c "import sys; from desk.fs_compat import ensure_private_dir; ensure_private_dir(sys.argv[1], protect_acl=True)" $StateDir
if ($LASTEXITCODE -ne 0) {{ throw "初始化 .relay 私有目录权限失败" }}
& $VenvPy -X utf8 -m desk.admin init --state $StateDir
if ($LASTEXITCODE -ne 0) {{ throw "初始化 .relay 状态目录失败" }}

Write-Step "同步成员角色目录 (.relay\\personas.json)..."
$PersonaArgs = @('-X', 'utf8', '-m', 'desk.member_registry', 'sync-local-persona', '--state', $StateDir, '--form', $Form)
$BundlePersonas = Join-Path $InstallDir 'avalon-personas.json'
if (Test-Path $BundlePersonas) {{ $PersonaArgs += @('--bundle-catalog', $BundlePersonas) }}
$TempPersonaFile = $null
try {{
    if ($PersonaJson) {{
        $TrimmedPersona = $PersonaJson.Trim()
        if ($TrimmedPersona.StartsWith('{{') -or $TrimmedPersona.StartsWith('[')) {{
            $TempPersonaFile = Join-Path $StateDir ('.persona-input-' + [guid]::NewGuid().ToString('N') + '.json')
            [IO.File]::WriteAllText($TempPersonaFile, $TrimmedPersona, $utf8)
            $PersonaArgs += @('--persona-json', $TempPersonaFile)
        }} elseif (Test-Path -LiteralPath $PersonaJson) {{
            $PersonaArgs += @('--persona-json', $PersonaJson)
        }} else {{
            $TempPersonaFile = Join-Path $StateDir ('.persona-input-' + [guid]::NewGuid().ToString('N') + '.json')
            [IO.File]::WriteAllText($TempPersonaFile, $PersonaJson, $utf8)
            $PersonaArgs += @('--persona-json', $TempPersonaFile)
        }}
    }}
    if ($NodeName) {{ $PersonaArgs += @('--display-name', $NodeName) }}
    if ($RoleTitle) {{ $PersonaArgs += @('--role-title', $RoleTitle) }}
    if ($PersonaPrompt) {{ $PersonaArgs += @('--persona-prompt', $PersonaPrompt) }}
    if ($VisualPreset) {{ $PersonaArgs += @('--visual-preset', $VisualPreset) }}
    $PersonaOutRaw = (& $VenvPy @PersonaArgs) | Out-String
    if ($LASTEXITCODE -ne 0) {{ throw "同步自定义成员角色配置失败" }}
}} finally {{
    if ($TempPersonaFile -and (Test-Path -LiteralPath $TempPersonaFile)) {{
        Remove-Item -LiteralPath $TempPersonaFile -Force -ErrorAction SilentlyContinue
    }}
}}
$EffectiveNodeName = $NodeName
$EffectiveRoleTitle = $RoleTitle
$EffectiveVisualPreset = $VisualPreset
try {{
    $PersonaOut = $PersonaOutRaw | ConvertFrom-Json
    if (-not $EffectiveNodeName -and $PersonaOut.persona.display_name) {{
        $EffectiveNodeName = [string]$PersonaOut.persona.display_name
    }}
    if (-not $EffectiveRoleTitle -and $PersonaOut.persona.role_title) {{
        $EffectiveRoleTitle = [string]$PersonaOut.persona.role_title
    }}
    if (-not $EffectiveVisualPreset -and $PersonaOut.persona.visual_preset) {{
        $EffectiveVisualPreset = [string]$PersonaOut.persona.visual_preset
    }}
}} catch {{ }}

Write-Step "确保本机 Saber 统筹身份与令牌已登记..."
$EnsureArgs = @('--state', $StateDir, '--form', $Form)
if ($EffectiveNodeName) {{ $EnsureArgs += @('--display-name', $EffectiveNodeName) }}
if ($EffectiveRoleTitle) {{ $EnsureArgs += @('--role-title', $EffectiveRoleTitle) }}
if ($PersonaPrompt) {{ $EnsureArgs += @('--persona-prompt', $PersonaPrompt) }}
if ($EffectiveVisualPreset) {{ $EnsureArgs += @('--visual-preset', $EffectiveVisualPreset) }}
& $VenvPy -X utf8 -m desk.admin ensure-saber @EnsureArgs | Out-Null
if ($LASTEXITCODE -ne 0) {{ throw "登记本机 Saber 身份失败" }}

Write-Step "执行开机本地 CLI Agent 自动扫描（只读探测，不修改任何外部 Agent 配置）..."
& $VenvPy -X utf8 -m desk.auto_discovery --state $StateDir --catalog (Join-Path $InstallDir 'fixtures\\catalog.json') | Out-Host

$HubLinkPath = Join-Path $StateDir 'hub-link.json'
$LocalPersonasFile = Join-Path $StateDir 'personas.json'
if ($HubUrl) {{
    Write-Step "配置中枢 Hub 零入站出站联邦链接：$HubUrl"
    $PairArgs = @(
        '-X', 'utf8', '-m', 'desk.node_federation', 'pair-spoke',
        '--hub-url', $HubUrl.TrimEnd('/'),
        '--state', $StateDir,
        '--out-config', $HubLinkPath,
        '--form', $Form,
        '--node-id', $NodeId,
        '--local-relay-url', "http://127.0.0.1:$Port",
        '--local-saber-url', "http://127.0.0.1:$SaberPort"
    )
    if ($EffectiveNodeName) {{
        $PairArgs += @('--node-name', $EffectiveNodeName)
    }}
    if ($EffectiveRoleTitle) {{
        $PairArgs += @('--role-title', $EffectiveRoleTitle)
    }}
    if ($EffectiveVisualPreset) {{
        $PairArgs += @('--visual-preset', $EffectiveVisualPreset)
    }}
    if (Test-Path $LocalPersonasFile) {{
        $PairArgs += @('--persona-file', $LocalPersonasFile)
    }}
    if ($CaFile -and (Test-Path $CaFile)) {{
        $PairArgs += @('--ca-file', $CaFile)
    }}
    if ($PairCode -and $PairActor) {{
        Write-Step "使用配对码绑定中枢成员 $PairActor ..."
        $PairArgs += @('--pair-actor', $PairActor, '--code-stdin')
        $PairCode | & $VenvPy @PairArgs | Out-Host
    }} else {{
        & $VenvPy @PairArgs | Out-Host
    }}
    if ($LASTEXITCODE -ne 0) {{ throw "配置或配对中枢 Hub 联邦链接失败（请检查 Hub 地址、CA 证书与配对码）" }}
}}

$ServiceEntry = Join-Path $InstallDir 'desktop\\relay_service_entry.py'
$SvcArgs = @(
    '-I', '-X', 'utf8', $ServiceEntry, 'run',
    '--state', $StateDir,
    '--port', "$Port",
    '--catalog', (Join-Path $InstallDir 'fixtures\\catalog.json'),
    '--mcp-http-port', "$McpPort",
    '--saber-form', $Form,
    '--node-id', $NodeId,
    '--auto-discover-agents'
)
if ($EffectiveNodeName) {{
    $SvcArgs += @('--node-name', $EffectiveNodeName)
}}
if ($EnableSaber) {{
    $SvcArgs += @('--saber', '--saber-port', "$SaberPort", '--saber-python', $SaberPy)
}}
if (Test-Path $HubLinkPath) {{
    $SvcArgs += @('--hub-link', $HubLinkPath)
}}

$RunnerExe = if (Test-Path $VenvPyW) {{ $VenvPyW }} else {{ $VenvPy }}
$EscapedArgs = ($SvcArgs | ForEach-Object {{
    if ($_ -match '[\\s"]') {{ '"' + ($_ -replace '"', '\\"') + '"' }} else {{ $_ }}
}}) -join ' '

Write-Step "注册抗重启/抗崩溃 Windows 计划任务（15s 延迟 + 失败自动重启 999 次 + 5 分钟巡检看门狗）..."
$MarkerFile = Join-Path $StateDir 'windows-service.id'
if (-not (Test-Path $MarkerFile)) {{
    [Guid]::NewGuid().ToString() | Set-Content -Encoding ASCII $MarkerFile
}}
$Marker = (Get-Content -Raw $MarkerFile).Trim()
$Sid = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value
$TaskName = "Avalon-Node-$Sid-$NodeId"
$Description = "Avalon local node (current user) $Marker"

$Sched = New-Object -ComObject 'Schedule.Service'
$Sched.Connect()
$RootFolder = $Sched.GetFolder('\\')
$ExistingTask = $null
try {{ $ExistingTask = $RootFolder.GetTask($TaskName) }} catch {{ }}
if ($null -ne $ExistingTask -and $ExistingTask.Definition.RegistrationInfo.Description -ne $Description) {{
    throw "同名计划任务 $TaskName 由其他安装管理，已保留原任务。"
}}

$LogonType = if ($AtStartup) {{ 2 }} else {{ 3 }}
$Def = $Sched.NewTask(0)
$Def.RegistrationInfo.Description = $Description
$Def.Principal.UserId = $Sid
$Def.Principal.LogonType = $LogonType
$Def.Principal.RunLevel = 0
$Def.Settings.MultipleInstances = 2
$Def.Settings.ExecutionTimeLimit = 'PT0S'
$Def.Settings.StartWhenAvailable = $true
$Def.Settings.DisallowStartIfOnBatteries = $false
$Def.Settings.StopIfGoingOnBatteries = $false
$Def.Settings.RestartCount = 999
$Def.Settings.RestartInterval = 'PT1M'

$TriggerType = if ($AtStartup) {{ 8 }} else {{ 9 }}
$PrimaryTr = $Def.Triggers.Create($TriggerType)
$PrimaryTr.Delay = 'PT15S'
if (-not $AtStartup) {{ $PrimaryTr.UserId = $Sid }}

$WatchdogTr = $Def.Triggers.Create(1)
$WatchdogTr.StartBoundary = (Get-Date).AddMinutes(1).ToString('yyyy-MM-ddTHH:mm:ss')
$WatchdogTr.Repetition.Interval = 'PT5M'
$WatchdogTr.Repetition.StopAtDurationEnd = $false
$WatchdogTr.Enabled = $true

$Action = $Def.Actions.Create(0)
$Action.Path = $RunnerExe
$Action.Arguments = $EscapedArgs
$Action.WorkingDirectory = $InstallDir

$RegFlag = if ($null -eq $ExistingTask) {{ 2 }} else {{ 4 }}
$Task = $RootFolder.RegisterTaskDefinition($TaskName, $Def, $RegFlag, $Sid, $null, $LogonType, $null)
if ($Task.State -in 2, 4) {{
    $Task.Stop(0)
    for ($w = 0; $w -lt 50 -and $Task.State -in 2, 4; $w++) {{ Start-Sleep -Milliseconds 100 }}
}}
$null = $Task.Run($null)

if (-not $NoShortcut) {{
    $Browser = @(
        "${{env:ProgramFiles(x86)}}\\Microsoft\\Edge\\Application\\msedge.exe",
        "$env:ProgramFiles\\Microsoft\\Edge\\Application\\msedge.exe",
        "$env:ProgramFiles\\Google\\Chrome\\Application\\chrome.exe",
        "$env:LOCALAPPDATA\\Google\\Chrome\\Application\\chrome.exe"
    ) | Where-Object {{ Test-Path $_ }} | Select-Object -First 1

    if ($Browser) {{
        $Wsh = New-Object -ComObject WScript.Shell
        $AvalonIcon = Join-Path $InstallDir 'avalon.ico'
        $ShortcutTargets = @(
            (Join-Path ([Environment]::GetFolderPath('Desktop')) 'Avalon.lnk'),
            (Join-Path ([Environment]::GetFolderPath('Programs')) 'Avalon.lnk')
        )
        foreach ($LnkPath in $ShortcutTargets) {{
            try {{
                $Sc = $Wsh.CreateShortcut($LnkPath)
                $Sc.TargetPath = $Browser
                $Sc.Arguments = "--app=http://127.0.0.1:$Port"
                $Sc.WorkingDirectory = $InstallDir
                $Sc.Description = "Avalon · 阿瓦隆星海理想乡 ($Form)"
                if (Test-Path $AvalonIcon) {{
                    $Sc.IconLocation = "$AvalonIcon,0"
                }}
                $Sc.Save()
            }} catch {{ }}
        }}
        Write-Step "已创建桌面与开始菜单 Avalon 应用快捷方式。"
    }}
}}

Write-Step "等待本机 Avalon 中继就绪（http://127.0.0.1:$Port）..."
$Ready = $false
for ($i = 0; $i -lt 30; $i++) {{
    try {{
        $Resp = Invoke-RestMethod -Uri "http://127.0.0.1:$Port/healthz" -UseBasicParsing -MaximumRedirection 0 -TimeoutSec 2 -ErrorAction Stop
        if ($Resp.ok -eq $true -and $Resp.service -eq 'avalon-relaydesk') {{ $Ready = $true; break }}
    }} catch {{ }}
    Start-Sleep -Milliseconds 500
}}

Write-Host ""
Write-Host "============================================================" -ForegroundColor Green
Write-Host "  Avalon v{BUNDLE_VERSION} Windows 节点安装完成" -ForegroundColor Green
Write-Host "  形态 / 节点：$Form / $NodeId" -ForegroundColor White
Write-Host "  本机控制台：http://127.0.0.1:$Port" -ForegroundColor White
Write-Host "  如需本机登录令牌，请在私密窗口运行 .\\Avalon-Status.ps1 -ShowToken" -ForegroundColor Yellow
Write-Host "  服务状态：$(if ($Ready) {{ '在线运行中' }} else {{ '后台启动中，请运行 .\\Avalon-Status.ps1 核对' }})" -ForegroundColor White
Write-Host "============================================================" -ForegroundColor Green
"""
    return UTF8_BOM + script.replace("\r\n", "\n").replace("\n", "\r\n").encode("utf-8")


def render_status_ps1() -> bytes:
    script = f"""<#
.SYNOPSIS
    检查本机 Windows Avalon v{BUNDLE_VERSION} 服务、Saber Sidecar、自动发现与联邦状态
#>
param(
    [int]$Port = 8765,
    [int]$SaberPort = 8779,
    [int]$McpPort = 8775,
    [switch]$ShowToken
)

$ErrorActionPreference = 'Continue'
$InstallDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$StateDir = Join-Path $InstallDir '.relay'
$VenvPy = Join-Path $InstallDir '.venv\\Scripts\\python.exe'

Write-Host "=== Avalon v{BUNDLE_VERSION} Windows 节点状态 ===" -ForegroundColor Cyan

$Sid = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value
$Sched = New-Object -ComObject 'Schedule.Service'
$Sched.Connect()
$Tasks = $Sched.GetFolder('\\').GetTasks(0) | Where-Object {{ $_.Name -like "Avalon-Node-$Sid-*" }}
if ($Tasks) {{
    foreach ($t in $Tasks) {{
        Write-Host ("计划任务: {{0}} | 状态={{1}} | 上次结果={{2}} | 上次运行={{3}}" -f $t.Name, $t.State, $t.LastTaskResult, $t.LastRunTime)
    }}
}} else {{
    Write-Host "计划任务: 未注册（请先运行 .\\Install-Avalon.ps1）" -ForegroundColor Yellow
}}

foreach ($Svc in @(
    @{{ Name="Avalon Relay (:$Port)"; Url="http://127.0.0.1:$Port/healthz"; Service='avalon-relaydesk' }},
    @{{ Name="协作 MCP (:$McpPort)"; Url="http://127.0.0.1:$McpPort/healthz"; Service='avalon-mcp-http' }},
    @{{ Name="Saber Native-Lite (:$SaberPort)"; Url="http://127.0.0.1:$SaberPort/health"; Service='native-lite' }}
)) {{
    try {{
        $body = Invoke-RestMethod -Uri $Svc.Url -UseBasicParsing -MaximumRedirection 0 -TimeoutSec 2 -ErrorAction Stop
        $ok = $body.ok -eq $true -and $(if ($Svc.Service -eq 'native-lite') {{
            $body.ready -eq $true -and $body.engine -eq 'native-lite'
        }} else {{ $body.service -eq $Svc.Service }})
        if ($ok) {{ Write-Host ("{{0}} ONLINE" -f $Svc.Name) -ForegroundColor Green }}
        else {{ Write-Host ("{{0}} 身份或状态不符" -f $Svc.Name) -ForegroundColor Yellow }}
    }} catch {{
        Write-Host ("{{0}} 服务无响应或返回异常" -f $Svc.Name) -ForegroundColor Yellow
    }}
}}

if (Test-Path $VenvPy) {{
    $HubLink = Join-Path $StateDir 'hub-link.json'
    if (Test-Path $HubLink) {{
        $Cfg = Get-Content -Raw $HubLink | ConvertFrom-Json
        Write-Host ("联邦中枢: {{0}} (形态={{1}}, 节点={{2}}, 0 入站端口)" -f $Cfg.hub_url, $Cfg.form_id, $Cfg.node_id)
    }} else {{
        Write-Host "联邦中枢: 独立本地模式（尚未绑定 Hub）"
    }}
    if ($ShowToken) {{
        $Tok = (& $VenvPy -X utf8 -m desk.admin login --state $StateDir).Trim()
        Write-Host "本机登录令牌: $Tok" -ForegroundColor Yellow
    }}
}}
$LogPath = Join-Path $StateDir 'service.log'
if (Test-Path $LogPath) {{
    Write-Host "--- 最近服务日志 (.relay\\service.log) ---" -ForegroundColor DarkGray
    Get-Content -Path $LogPath -Tail 12 -ErrorAction SilentlyContinue | Out-Host
}}
"""
    return UTF8_BOM + script.replace("\r\n", "\n").replace("\n", "\r\n").encode("utf-8")


def render_repair_ps1(*, default_form: str = "traveler", default_hub_url: str = "", default_node_id: str = "") -> bytes:
    try:
        clean_form = normalize_form_id(default_form, default="traveler")
    except Fault as exc:
        raise ValueError(str(exc)) from None
    clean_node_id = _validate_default_node_id(default_node_id)
    clean_hub_url = _validate_default_hub_url(default_hub_url)
    ps_form = escape_ps_single_quoted(clean_form, "default_form")
    ps_node_id = escape_ps_single_quoted(clean_node_id, "default_node_id")
    ps_hub_url = escape_ps_single_quoted(clean_hub_url, "default_hub_url")

    script = f"""<#
.SYNOPSIS
    一键修复本机 Windows Avalon v{BUNDLE_VERSION} 权限、自动发现与开机计划任务
#>
param(
    [string]$Form = '{ps_form}',
    [string]$NodeId = '{ps_node_id}',
    [string]$NodeName = '',
    [string]$RoleTitle = '',
    [string]$PersonaPrompt = '',
    [string]$VisualPreset = '',
    [string]$PersonaJson = '',
    [string]$HubUrl = '{ps_hub_url}',
    [switch]$AtStartup
)

$ErrorActionPreference = 'Stop'
$Form = $Form.Trim().ToLower()
if ($Form -cnotmatch '^[a-z][a-z0-9_-]{{1,31}}$') {{
    throw "无效的 Saber 形态标识 '$Form'（须为 2-32 位小写字母开头，仅含小写字母、数字、下划线或连字符；内置预设：knight, scholar, traveler, explorer, poet）"
}}
if ($NodeId) {{
    $NodeId = $NodeId.Trim().ToLower()
    if ($NodeId -cnotmatch '^[a-z0-9][a-z0-9._-]{{1,47}}$') {{
        throw "无效的节点标识 '$NodeId'（须为 2-48 位小写字母、数字、点、下划线或连字符）"
    }}
}}
if ($HubUrl) {{
    $HubUrl = $HubUrl.Trim()
    if ($HubUrl -notmatch '^https?://[^\\s''"`;$]+$') {{
        throw "无效的中枢 Hub 地址 '$HubUrl'（须为有效的 http/https 地址且不含空白或引号）"
    }}
}}
$InstallDir = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $InstallDir
$StateDir = Join-Path $InstallDir '.relay'
$VenvPy = Join-Path $InstallDir '.venv\\Scripts\\python.exe'

Write-Host "[Avalon Repair] 正在停止已有 Avalon 计划任务..." -ForegroundColor Cyan
$Sid = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value
$Sched = New-Object -ComObject 'Schedule.Service'
$Sched.Connect()
$Tasks = $Sched.GetFolder('\\').GetTasks(0) | Where-Object {{ $_.Name -like "Avalon-Node-$Sid-*" }}
foreach ($t in $Tasks) {{
    if ($t.State -in 2, 4) {{ $t.Stop(0) }}
}}

if ((Test-Path $VenvPy) -and (Test-Path $StateDir)) {{
    Write-Host "[Avalon Repair] 核验 .relay 目录权限并重扫本机 CLI Agent..." -ForegroundColor Cyan
    & $VenvPy -X utf8 -m desk.auto_discovery --state $StateDir --catalog (Join-Path $InstallDir 'fixtures\\catalog.json') | Out-Host
}}

$InstallArgs = @('-Form', $Form)
if ($NodeId) {{ $InstallArgs += @('-NodeId', $NodeId) }}
if ($NodeName) {{ $InstallArgs += @('-NodeName', $NodeName) }}
if ($RoleTitle) {{ $InstallArgs += @('-RoleTitle', $RoleTitle) }}
if ($PersonaPrompt) {{ $InstallArgs += @('-PersonaPrompt', $PersonaPrompt) }}
if ($VisualPreset) {{ $InstallArgs += @('-VisualPreset', $VisualPreset) }}
if ($PersonaJson) {{ $InstallArgs += @('-PersonaJson', $PersonaJson) }}
if ($HubUrl) {{ $InstallArgs += @('-HubUrl', $HubUrl) }}
if ($AtStartup) {{ $InstallArgs += '-AtStartup' }}
Write-Host "[Avalon Repair] 重新注册并启动抗崩溃计划任务..." -ForegroundColor Cyan
& (Join-Path $InstallDir 'Install-Avalon.ps1') @InstallArgs
"""
    return UTF8_BOM + script.replace("\r\n", "\n").replace("\n", "\r\n").encode("utf-8")


def render_start_cmd() -> bytes:
    cmd = """@echo off
setlocal
set "ROOT=%~dp0"
set "URL=http://127.0.0.1:8765"

if exist "%ProgramFiles(x86)%\\Microsoft\\Edge\\Application\\msedge.exe" (
    start "" "%ProgramFiles(x86)%\\Microsoft\\Edge\\Application\\msedge.exe" --app=%URL%
    exit /b 0
)
if exist "%ProgramFiles%\\Microsoft\\Edge\\Application\\msedge.exe" (
    start "" "%ProgramFiles%\\Microsoft\\Edge\\Application\\msedge.exe" --app=%URL%
    exit /b 0
)
if exist "%ProgramFiles%\\Google\\Chrome\\Application\\chrome.exe" (
    start "" "%ProgramFiles%\\Google\\Chrome\\Application\\chrome.exe" --app=%URL%
    exit /b 0
)
start "" %URL%
exit /b 0
"""
    return cmd.replace("\r\n", "\n").replace("\n", "\r\n").encode("ascii")


def render_readme_windows(*, default_form: str = "traveler") -> bytes:
    form_meta = resolve_form_metadata(default_form)
    md = f"""# Avalon v{BUNDLE_VERSION} Windows 便携完整版使用指南

本压缩包为 **Avalon v{BUNDLE_VERSION} 零编译便携完整节点**，包含完整中继控制台（`:8765`）、统一 Streamable HTTP MCP（`:8775`）、Saber Native-Lite 服务（`:8779`，默认形态：**{form_meta['name']} / {default_form}**）、零密钥角色预设目录（`avalon-personas.json`）与开机本地 CLI Agent 自动扫描。

> **安全边界**：本安装包不含任何令牌、私钥、状态数据库或宿主机路径。开机扫描严格只读，**绝不自动改写**你的 `~/.codex`、`~/.claude`、`~/.gemini` 或 `%APPDATA%` 外部 Agent 配置。

## 三步启动（Windows 10 / 11）

1. **解压**到任意本地普通目录（例如 `C:\\Avalon`，避免 OneDrive/同步盘目录）。
2. 在解压目录打开 **PowerShell**，运行一键安装：
   ```powershell
   powershell -ExecutionPolicy Bypass -File .\\Install-Avalon.ps1 -Form {default_form}
   ```
   - 支持内置预设（`knight` / `scholar` / `traveler` / `explorer` / `poet`）以及任意 2-32 位小写 slug 自定义角色（配合 `-NodeName` / `-RoleTitle` / `-PersonaPrompt` / `-VisualPreset` / `-PersonaJson`）。
   - 如需在登录桌面之前也自动开机拉起（无值守主机），追加 `-AtStartup`。
   - 桌面与开始菜单会创建 **Avalon** 独立窗口快捷方式。Saber 默认使用中继的 Python，不下载 ADK。原有的 `-SkipSaberVenv` 参数仍可跳过启动 Saber。
3. 双击桌面 **Avalon** 或运行 `Start-Avalon.cmd`。仅在需要手动登录时，在私密窗口运行 `.\\Avalon-Status.ps1 -ShowToken` 查看令牌。请勿把带令牌的输出发给其他人。

## 零公网暴露接入 Linux 中枢 Hub（支持局域网 & Tailscale 100.x）

Windows 节点无需开放任何入站端口，纯出站连接中枢 Hub 的私网 HTTPS 配对口（`:8767`）：

```powershell
powershell -ExecutionPolicy Bypass -File .\\Install-Avalon.ps1 `
  -Form {default_form} `
  -HubUrl "https://<HUB_LAN_OR_TAILSCALE_IP>:8767" `
  -PairActor "win-{default_form}" `
  -PairCode "<中枢颁发的配对码>" `
  -CaFile ".\\ca.pem"
```

后续安装 Tailscale 后，只需把 `-HubUrl` 改为你的 `https://100.x.y.z:8767` 再跑一次上述命令即可一键无缝切换至 Tailscale 私网加密通道。

## 日常运维与故障自愈

- 查看运行状态与登录令牌：`powershell -ExecutionPolicy Bypass -File .\\Avalon-Status.ps1 -ShowToken`
- 异常重启/权限修复：`powershell -ExecutionPolicy Bypass -File .\\Avalon-Repair.ps1`
- 计划任务内置 **15 秒启动延迟 + 崩溃 1 分钟重启（999 次）+ 每 5 分钟巡检看门狗**，彻底消除 Windows 重启后 Codex/Agent 静默掉线。
"""
    return md.encode("utf-8")


def build_public_personas_catalog(
    *,
    personas: list[dict[str, Any]] | dict[str, Any] | None = None,
    state_dir: str | Path | None = None,
    extra_form: str | None = None,
) -> dict[str, Any]:
    """Build a strictly zero-secret public `avalon-personas.json` catalog."""
    presets = [dict(p) for p in BUILTIN_PRESETS]
    members_map: dict[str, dict[str, Any]] = {}

    def _add_clean(entry: dict[str, Any]) -> None:
        if not isinstance(entry, dict):
            return
        raw_id = str(entry.get("form_id") or entry.get("id") or "").strip().lower()
        if not raw_id or not FORM_ID_RE.fullmatch(raw_id):
            return
        if entry.get("archived"):
            return
        vp = str(entry.get("visual_preset") or "").strip().lower()
        if vp not in VISUAL_PRESETS:
            vp = raw_id if raw_id in VISUAL_PRESETS else "knight"
        display_name = str(entry.get("display_name") or entry.get("name") or raw_id).strip()[:80]
        role_title = str(entry.get("role_title") or entry.get("role_summary") or "").strip()[:80]
        persona_prompt = str(entry.get("persona_prompt") or entry.get("persona_focus") or "").strip()[:2000]
        accent_tone = str(entry.get("accent_tone") or "cobalt").strip().lower()
        caps_raw = entry.get("capabilities") if isinstance(entry.get("capabilities"), list) else []
        caps = [str(c).strip()[:64] for c in caps_raw[:16] if str(c).strip()]
        clean_entry = {
            "id": str(entry.get("id") or raw_id).strip().lower(),
            "form_id": raw_id,
            "display_name": display_name,
            "role_title": role_title,
            "persona_prompt": persona_prompt,
            "capabilities": caps,
            "visual_preset": vp,
            "accent_tone": accent_tone,
            "is_preset": bool(entry.get("is_preset", False)),
            "is_custom": bool(entry.get("is_custom", raw_id not in SABER_FORMS)),
        }
        serialized = json.dumps(clean_entry, ensure_ascii=False)
        if PRIVATE_MATERIAL.search(serialized) or SECRET_CONTENT_RE.search(serialized):
            raise ValueError(f"自定义角色 {raw_id!r} 包含敏感路径或凭据，禁止打包")
        members_map[clean_entry["id"]] = clean_entry

    if state_dir is not None:
        sdir = Path(state_dir)
        db_path = sdir / "central.sqlite"
        if db_path.is_file():
            reg = MemberRegistry(db_path, state_dir=sdir)
            for item in reg.export_public_catalog(include_archived=False).get("members", []):
                _add_clean(item)
        pfile = sdir / "personas.json"
        if pfile.is_file():
            try:
                loaded = json.loads(pfile.read_text(encoding="utf-8-sig"))
                if isinstance(loaded, dict):
                    for item in loaded.get("members") or []:
                        _add_clean(item)
                elif isinstance(loaded, list):
                    for item in loaded:
                        _add_clean(item)
            except (OSError, ValueError):
                pass

    if isinstance(personas, dict):
        for item in personas.get("members") or []:
            _add_clean(item)
    elif isinstance(personas, list):
        for item in personas:
            _add_clean(item)

    if extra_form and extra_form not in SABER_FORMS and extra_form not in members_map:
        meta = resolve_form_metadata(extra_form, state_dir=state_dir)
        _add_clean({
            "id": extra_form,
            "form_id": extra_form,
            "display_name": meta["name"],
            "role_title": meta["role_title"],
            "persona_prompt": meta["persona_focus"],
            "capabilities": [],
            "visual_preset": meta["visual_preset"],
            "accent_tone": "cobalt",
            "is_preset": False,
            "is_custom": True,
        })

    return {
        "schema": "avalon.personas.v1",
        "max_federated_nodes": get_max_federated_nodes(),
        "presets": presets,
        "members": list(members_map.values()),
    }


_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_BRAND_MANIFEST_ARCNAME = "assets/brand/avalon/asset-manifest.json"
_BRAND_SECTIONS = ("typography_assets", "character_assets", "scene_assets", "mascot_assets")


def _png_chunk(tag: bytes, payload: bytes) -> bytes:
    crc = zlib.crc32(tag + payload) & 0xFFFFFFFF
    return struct.pack(">I", len(payload)) + tag + payload + struct.pack(">I", crc)


def _encode_rgba_png(size: int, rgba: bytearray) -> bytes:
    stride = size * 4
    rows = bytearray()
    for y in range(size):
        rows.append(0)
        start = y * stride
        rows.extend(rgba[start : start + stride])
    ihdr = struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", zlib.compress(bytes(rows), 9))
        + _png_chunk(b"IEND", b"")
    )


def _pack_png_ico(frames: list[tuple[int, bytes]]) -> bytes:
    header = struct.pack("<HHH", 0, 1, len(frames))
    entries = bytearray()
    payloads = bytearray()
    offset = 6 + 16 * len(frames)
    for size, png_bytes in frames:
        dim = 0 if size >= 256 else size
        entries.extend(struct.pack("<BBBBHHII", dim, dim, 0, 0, 1, 32, len(png_bytes), offset))
        payloads.extend(png_bytes)
        offset += len(png_bytes)
    return header + bytes(entries) + bytes(payloads)


def _blend_pixel(buf: bytearray, idx: int, r: int, g: int, b: int, a: float) -> None:
    if a <= 0.0:
        return
    if a >= 1.0:
        buf[idx] = r
        buf[idx + 1] = g
        buf[idx + 2] = b
        buf[idx + 3] = 255
        return
    da = buf[idx + 3] / 255.0
    out_a = a + da * (1.0 - a)
    if out_a <= 1e-6:
        return
    buf[idx] = int(round((r * a + buf[idx] * da * (1.0 - a)) / out_a))
    buf[idx + 1] = int(round((g * a + buf[idx + 1] * da * (1.0 - a)) / out_a))
    buf[idx + 2] = int(round((b * a + buf[idx + 2] * da * (1.0 - a)) / out_a))
    buf[idx + 3] = int(round(out_a * 255.0))


def _render_avalon_rgba_pure(size: int) -> bytearray:
    """Neutral indicator for the portable launcher without Pillow."""
    buf = bytearray(size * size * 4)
    for py in range(size):
        y = (py + 0.5) * 64 / size
        for px in range(size):
            x = (px + 0.5) * 64 / size
            if math.hypot(max(0, abs(x - 32) - 17), max(0, abs(y - 32) - 17)) > 15:
                continue
            index = 4 * (py * size + px)
            rgb = (23, 40, 60)
            for cx, cy, fill in ((46, 23, (104, 215, 203)), (18, 41, (237, 246, 255))):
                if (15 <= x <= 49 and abs(y - cy) <= 3) or math.hypot(x - cx, y - cy) < 7:
                    rgb = fill
            buf[index:index + 4] = bytes((*rgb, 255))
    return buf


def render_avalon_ico_bytes(root: Path = ROOT) -> bytes:
    """Build the project icon via gen_icons.py and Pillow, with a neutral offline fallback."""
    gen_script = Path(root) / "desktop" / "scripts" / "gen_icons.py"
    if gen_script.is_file():
        try:
            from PIL import Image  # noqa: F401

            spec = importlib.util.spec_from_file_location("_avalon_gen_icons", gen_script)
            if spec and spec.loader:
                mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(mod)
                master = mod.render_avalon_master(1024)
                ico_master = master.resize((256, 256), Image.Resampling.LANCZOS)
                buf = BytesIO()
                ico_master.save(
                    buf,
                    format="ICO",
                    sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)],
                )
                ico_bytes = buf.getvalue()
                if len(ico_bytes) >= 22 and ico_bytes[:4] == b"\x00\x00\x01\x00":
                    return ico_bytes
        except Exception:
            pass

    frames = [(sz, _encode_rgba_png(sz, _render_avalon_rgba_pure(sz))) for sz in (32, 64)]
    return _pack_png_ico(frames)


def verify_bundle_zip(zip_path: str | Path) -> dict:
    """Verify a built Windows Portable Avalon zip contains required files, required brand assets, and ZERO secrets."""
    target = Path(zip_path)
    required = {
        "Install-Avalon.ps1",
        "Avalon-Status.ps1",
        "Avalon-Repair.ps1",
        "Start-Avalon.cmd",
        "README-Windows.md",
        "avalon.ico",
        "avalon-bundle.json",
        "avalon-personas.json",
        _BRAND_MANIFEST_ARCNAME,
        "assets/brand/avalon/ASSETS_LICENSE.md",
        "desk/service.py",
        "desk/server.py",
        "desk/fs_compat.py",
        "desk/auto_discovery.py",
        "desk/node_federation.py",
        "desk/member_registry.py",
        "desk/windows_startup.py",
        "desktop/relay_service_entry.py",
        "requirements-binding.lock",
        "requirements-saber.lock",
        "LICENSE",
        "TRADEMARKS.md",
        "NOTICE",
        "saber_agent/daemon.py",
        "web/index.html",
        "web/app.js",
        "web/saber-stage.js",
    }
    issues: list[str] = []
    verified_brand_assets = 0
    with zipfile.ZipFile(target, "r") as zf:
        names = set(zf.namelist())
        missing = sorted(required - names)
        if missing:
            issues.append(f"缺少必需文件：{', '.join(missing)}")

        if "avalon.ico" in names:
            ico_raw = zf.read("avalon.ico")
            if len(ico_raw) < 22 or ico_raw[:4] != b"\x00\x00\x01\x00":
                issues.append("avalon.ico 图标文件头无效")

        if _BRAND_MANIFEST_ARCNAME in names:
            try:
                brand_manifest = json.loads(zf.read(_BRAND_MANIFEST_ARCNAME).decode("utf-8-sig"))
            except (UnicodeDecodeError, ValueError) as exc:
                issues.append(f"品牌清单 JSON 解析失败：{exc}")
                brand_manifest = None

            if isinstance(brand_manifest, dict):
                for sym in brand_manifest.get("symbols") or []:
                    if not isinstance(sym, dict):
                        continue
                    rel = str(sym.get("path") or "").replace("\\", "/").strip()
                    if rel and rel not in names:
                        issues.append(f"缺少必需品牌矢量符号：{rel}")

                for section in _BRAND_SECTIONS:
                    for entry in brand_manifest.get(section) or []:
                        if not isinstance(entry, dict):
                            continue
                        if entry.get("optional_local_asset", True) is not False:
                            continue
                        rel = str(entry.get("path") or "").replace("\\", "/").strip()
                        if not rel:
                            continue
                        if rel not in names:
                            issues.append(f"缺少必需品牌资产（optional_local_asset=false）：{rel}")
                            continue
                        raw_asset = zf.read(rel)
                        lic = entry.get("license")
                        if not isinstance(lic, str) or not lic.strip():
                            issues.append(f"必需品牌资产缺少 license 声明：{rel}")
                        expected_sha = entry.get("sha256")
                        actual_sha = hashlib.sha256(raw_asset).hexdigest()
                        if not isinstance(expected_sha, str) or not _SHA256_RE.fullmatch(expected_sha.lower()):
                            issues.append(f"必需品牌资产缺少合法 sha256：{rel}")
                        elif actual_sha != expected_sha.lower():
                            issues.append(f"必需品牌资产 SHA-256 校验失败：{rel}")
                        elif "bytes" in entry and entry.get("bytes") != len(raw_asset):
                            issues.append(f"必需品牌资产字节数不一致：{rel}")
                        else:
                            verified_brand_assets += 1

        for name in sorted(names):
            rel = Path(name)
            if _is_excluded_path(rel):
                issues.append(f"包含禁止打包的路径：{name}")
            if rel.suffix.lower() in {".py", ".ps1", ".cmd", ".md", ".json", ".js", ".css", ".html", ".txt"}:
                raw = zf.read(name)
                text = raw.decode("utf-8-sig", errors="ignore")
                if SECRET_CONTENT_RE.search(text):
                    issues.append(f"文件 {name} 疑似包含密钥或凭据标记")
                if name == "avalon-personas.json":
                    if PRIVATE_MATERIAL.search(text):
                        issues.append("avalon-personas.json 包含私有路径或敏感标记")
                    try:
                        cat = json.loads(text)
                        if (
                            not isinstance(cat, dict)
                            or cat.get("schema") != "avalon.personas.v1"
                            or not isinstance(cat.get("presets"), list)
                            or not isinstance(cat.get("members"), list)
                        ):
                            issues.append("avalon-personas.json 格式无效")
                    except ValueError:
                        issues.append("avalon-personas.json JSON 解析失败")
    return {
        "ok": not issues,
        "file_count": len(names),
        "verified_brand_assets": verified_brand_assets,
        "issues": issues,
    }


def build_portable_bundle(
    out_path: str | Path,
    *,
    root: str | Path = ROOT,
    default_form: str = "traveler",
    default_hub_url: str = "",
    default_node_id: str = "",
    personas: list[dict[str, Any]] | dict[str, Any] | None = None,
    state_dir: str | Path | None = None,
) -> dict:
    """Build a reproducible, secret-free `Avalon-Windows-Portable-v3.5.4.zip` atomically."""
    try:
        clean_form = normalize_form_id(default_form, default="traveler")
    except Fault as exc:
        raise ValueError(str(exc)) from None
    clean_hub_url = _validate_default_hub_url(default_hub_url)
    clean_node_id = _validate_default_node_id(default_node_id)
    root_dir = Path(root).resolve()
    dest = Path(out_path).resolve()
    dest.parent.mkdir(parents=True, exist_ok=True)

    files = _collect_source_files(root_dir)
    files["Install-Avalon.ps1"] = render_install_ps1(
        default_form=clean_form,
        default_hub_url=clean_hub_url,
        default_node_id=clean_node_id,
    )
    files["Avalon-Status.ps1"] = render_status_ps1()
    files["Avalon-Repair.ps1"] = render_repair_ps1(
        default_form=clean_form,
        default_hub_url=clean_hub_url,
        default_node_id=clean_node_id,
    )
    files["Start-Avalon.cmd"] = render_start_cmd()
    files["README-Windows.md"] = render_readme_windows(default_form=clean_form)
    files["avalon.ico"] = render_avalon_ico_bytes(root_dir)
    personas_catalog = build_public_personas_catalog(
        personas=personas,
        state_dir=state_dir,
        extra_form=clean_form,
    )
    files["avalon-personas.json"] = (json.dumps(personas_catalog, ensure_ascii=False, indent=2) + "\n").encode("utf-8")

    manifest = {
        "name": "Avalon Windows Portable Full Bundle",
        "version": BUNDLE_VERSION,
        "built_at": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
        "default_form": clean_form,
        "default_hub_url": clean_hub_url,
        "personas_file": "avalon-personas.json",
        "file_count": len(files) + 1,
        "checksums_sha256": {
            k: hashlib.sha256(v).hexdigest()
            for k, v in sorted(files.items())
            if k in {
                "Install-Avalon.ps1",
                "Avalon-Status.ps1",
                "Avalon-Repair.ps1",
                "Start-Avalon.cmd",
                "avalon.ico",
                "avalon-personas.json",
                "assets/brand/avalon/asset-manifest.json",
                "desk/service.py",
                "saber_agent/daemon.py",
            }
        },
    }
    files["avalon-bundle.json"] = (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode("utf-8")

    with private_tempdir(dest.parent, prefix=".avalon-bundle-") as stage_dir:
        staged_zip = stage_dir / dest.name
        with zipfile.ZipFile(staged_zip, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
            for arcname, data in sorted(files.items()):
                info = zipfile.ZipInfo(arcname, date_time=(2026, 1, 1, 0, 0, 0))
                info.compress_type = zipfile.ZIP_DEFLATED
                zf.writestr(info, data)
        check = verify_bundle_zip(staged_zip)
        if not check["ok"]:
            raise ValueError("Windows 便携包校验未通过：" + "; ".join(check["issues"]))
        atomic_replace(staged_zip, dest)

    raw_bytes = dest.read_bytes()
    return {
        "ok": True,
        "archive": str(dest),
        "version": BUNDLE_VERSION,
        "default_form": clean_form,
        "file_count": check["file_count"],
        "size_bytes": len(raw_bytes),
        "sha256": hashlib.sha256(raw_bytes).hexdigest(),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    subs = parser.add_subparsers(dest="cmd", required=True)
    b = subs.add_parser("build", help="构建零编译 Windows Avalon 便携完整压缩包")
    b.add_argument("--out", type=Path, required=True, help="输出 zip 文件路径")
    b.add_argument("--root", type=Path, default=ROOT, help="Avalon 源码根目录")
    b.add_argument("--form", default="traveler", help="默认 Saber 形态标识（内置预设或 2-32 位小写 slug）")
    b.add_argument("--hub-url", default="", help="可选默认 Hub HTTPS 地址（不含密钥）")
    b.add_argument("--node-id", default="", help="可选默认节点 ID")
    b.add_argument("--state", type=Path, default=None, help="可选本地 .relay 状态目录（仅导出零密钥自定义角色目录）")
    b.add_argument("--personas-json", type=Path, default=None, help="可选自定义角色目录 JSON 文件")

    v = subs.add_parser("verify", help="校验已构建的 Windows 便携压缩包完整性与零密钥策略")
    v.add_argument("archive", type=Path)

    args = parser.parse_args(argv)
    if args.cmd == "build":
        extra_personas = None
        if args.personas_json and args.personas_json.is_file():
            extra_personas = json.loads(args.personas_json.read_text(encoding="utf-8-sig"))
        res = build_portable_bundle(
            args.out,
            root=args.root,
            default_form=args.form,
            default_hub_url=args.hub_url,
            default_node_id=args.node_id,
            personas=extra_personas,
            state_dir=args.state,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    res = verify_bundle_zip(args.archive)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res["ok"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
