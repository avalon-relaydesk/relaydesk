# Run from the trusted handoff checkout in native Windows PowerShell.
[CmdletBinding()]
param(
    [string]$Pickup,
    [string]$TestProject,
    [string]$SessionFile,
    [switch]$MagpieBinding,
    [string]$MagpieRecord,
    [string]$SidebarObservation,
    [Parameter(Mandatory=$true)][ValidatePattern('^[a-fA-F0-9]{64}$')][string]$ExpectedCaSha256,
    [Parameter(Mandatory=$true)][uri]$ExpectedUrl,
    [string]$Task,
    [string]$ExpectedThread,
    [switch]$CreateTestProject,
    [switch]$ReportOnly,
    [switch]$SetupOnly,
    [ValidateSet('unverified','visible','missing','unavailable')]
    [string]$Sidebar = 'unverified'
)
$ErrorActionPreference = 'Stop'
$utf8NoBom = [System.Text.UTF8Encoding]::new($false)
$OutputEncoding = $utf8NoBom
try {
    [Console]::InputEncoding = $utf8NoBom
    [Console]::OutputEncoding = $utf8NoBom
} catch { }
$env:PYTHONUTF8 = '1'
$env:PYTHONIOENCODING = 'utf-8'
if ($MagpieRecord -and !$MagpieBinding) { throw '-MagpieRecord needs -MagpieBinding.' }
if ($MagpieBinding -and ($CreateTestProject -or $SessionFile)) {
    throw '-MagpieBinding requires the existing separately bound test project.'
}
if ($MagpieBinding -and !$TestProject -and !$ReportOnly -and !$SetupOnly) {
    throw 'Supply the existing -TestProject to verify its Magpie binding.'
}
if ($env:OS -ne 'Windows_NT' -or !$env:LOCALAPPDATA) { throw 'Run under the Windows desktop user in native Windows PowerShell.' }
$ip = $null
if ($ExpectedUrl.Scheme -ne 'https' -or $ExpectedUrl.UserInfo -or $ExpectedUrl.Query -or
    $ExpectedUrl.Fragment -or $ExpectedUrl.AbsolutePath -ne '/' -or
    ![Net.IPAddress]::TryParse($ExpectedUrl.Host, [ref]$ip) -or
    $ip.AddressFamily -ne [Net.Sockets.AddressFamily]::InterNetwork) {
    throw 'The expected endpoint must be a private IPv4 HTTPS origin.'
}
$bytes = $ip.GetAddressBytes()
if (!($bytes[0] -eq 10 -or ($bytes[0] -eq 172 -and $bytes[1] -ge 16 -and $bytes[1] -le 31) -or
    ($bytes[0] -eq 192 -and $bytes[1] -eq 168))) { throw 'Expected a home LAN endpoint.' }
$endpoint = $ExpectedUrl.AbsoluteUri.TrimEnd('/')
if ($Pickup) { $Pickup = (Resolve-Path -LiteralPath $Pickup).Path }
if (!$Task) {
    if (!$Pickup) { throw 'Supply -Task for an imported ticket, or -Pickup for the first run.' }
    $initialGrant = Get-Content -LiteralPath (Join-Path $Pickup 'handoff.json') -Raw -Encoding UTF8 | ConvertFrom-Json
    $Task = $initialGrant.task
}
$taskId = ([guid]$Task).ToString()
$state = Join-Path $env:LOCALAPPDATA "Relaydesk-Windows-$taskId"
$root = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..')).Path
$sid = [Security.Principal.WindowsIdentity]::GetCurrent().User
$sidType = [Security.Principal.SecurityIdentifier]

function Assert-OrdinaryPath([string]$Path) {
    if ((Get-Item -LiteralPath $Path -Force).Attributes -band [IO.FileAttributes]::ReparsePoint) {
        throw 'Use an ordinary local file or directory. A reparse point was found.'
    }
}
function Assert-PrivateAcl([string]$Path) {
    Assert-OrdinaryPath $Path
    $acl = Get-Acl -LiteralPath $Path
    if ($acl.GetOwner($sidType).Value -ne $sid.Value) { throw 'Private state owner mismatch.' }
    foreach ($rule in $acl.GetAccessRules($true, $true, $sidType)) {
        if ($rule.AccessControlType -eq 'Allow' -and $rule.IdentityReference.Value -ne $sid.Value) {
            throw 'The ticket state grants access to another principal. Check its ACL locally.'
        }
    }
}
function Save-PrivateFile([string]$Source, [string]$Destination) {
    if (Test-Path -LiteralPath $Destination) { Assert-PrivateAcl $Destination; return }
    Assert-OrdinaryPath $Source
    $temp = Join-Path $state ([guid]::NewGuid().ToString() + '.tmp')
    try {
        $out = [IO.File]::Open($temp, 'CreateNew', 'Write', 'None')
        try {
            $inputFile = [IO.File]::OpenRead($Source)
            try { $inputFile.CopyTo($out) } finally { $inputFile.Dispose() }
        } finally { $out.Dispose() }
        [IO.File]::Move($temp, $Destination)
    } finally { if ([IO.File]::Exists($temp)) { [IO.File]::Delete($temp) } }
}
function Get-Grant([string]$Directory) {
    $meta = Join-Path $Directory 'handoff.json'
    $pem = Join-Path $Directory 'ca.pem'
    Assert-OrdinaryPath $meta
    Assert-OrdinaryPath $pem
    $g = Get-Content -LiteralPath $meta -Raw -Encoding UTF8 | ConvertFrom-Json
    if ((Get-FileHash -Algorithm SHA256 -LiteralPath $pem).Hash -ne $ExpectedCaSha256 -or $g.ca_file_sha256 -ne $ExpectedCaSha256) {
        throw 'CA fingerprint mismatch. Obtain the verified pickup from the owner.'
    }
    if ($g.url -cne $endpoint -or $g.scope -cne 'windows-lan' -or $g.agent -cne 'frontend-lan' -or
        $g.task -ne $taskId -or ([guid]$g.thread) -eq [guid]::Empty -or
        ($ExpectedThread -and ([guid]$g.thread) -ne ([guid]$ExpectedThread))) {
        throw 'Handoff identity, endpoint or ticket mismatch.'
    }
    if ([datetimeoffset]::UtcNow -ge [datetimeoffset]$g.expires) { throw 'Grant expired. Ask the owner for a new ticket.' }
    return $g
}
function Run-Python([string[]]$Arguments) {
    & py -3 -X utf8 @Arguments
    if ($LASTEXITCODE -ne 0) { throw "Python command exited with code $LASTEXITCODE." }
}

if (!(Test-Path -LiteralPath $state)) {
    if (!$Pickup) { throw 'First run needs -Pickup pointing to the private handoff directory.' }
    $null = Get-Grant $Pickup
    $null = New-Item -ItemType Directory -Path $state
    $acl = [System.Security.AccessControl.DirectorySecurity]::new()
    $acl.SetOwner($sid)
    $acl.SetAccessRuleProtection($true, $false)
    $allow = [Security.AccessControl.FileSystemAccessRule]::new(
        $sid, 'FullControl', 'ContainerInherit,ObjectInherit', 'None', 'Allow')
    $acl.AddAccessRule($allow)
    Set-Acl -LiteralPath $state -AclObject $acl
}
Assert-PrivateAcl $state
if (!(Get-Acl -LiteralPath $state).AreAccessRulesProtected) { throw 'Private ticket directory must have a protected ACL.' }
if ($Pickup) {
    $null = Get-Grant $Pickup
    foreach ($file in @('handoff.json', 'ca.pem', 'frontend.token')) {
        Save-PrivateFile (Join-Path $Pickup $file) (Join-Path $state $file)
    }
}
foreach ($item in Get-ChildItem -LiteralPath $state -Force) { Assert-PrivateAcl $item.FullName }
$grant = Get-Grant $state
$token = Join-Path $state 'frontend.token'
$ca = Join-Path $state 'ca.pem'
$catalog = Join-Path $state 'catalog.json'
$journal = Join-Path $state 'worker.sqlite'
$origin = Join-Path $state 'project-origin.txt'
function Report-Ticket {
    $report = @('-m','probes.windows','report','--url',$grant.url,'--thread',$grant.thread,'--task',$grant.task,
                 '--agent',$grant.agent,'--token-file',$token,'--ca-file',$ca,'--journal',$journal,'--catalog',$catalog,
                 '--sidebar',$Sidebar,'--post')
    if ($SidebarObservation) { $report += @('--sidebar-observation',$SidebarObservation) }
    Run-Python $report
}
Push-Location -LiteralPath $root
try {
    if ($ReportOnly -and !$SetupOnly) { Report-Ticket; return }
    $check = @'
import json, sys
from pathlib import Path
from desk.worker import Client
if sys.version_info < (3, 11):
    raise SystemExit("Python 3.11+ required")
s = Path(sys.argv[1])
h = json.loads((s / "handoff.json").read_text(encoding="utf-8"))
c = Client(h["url"], (s / "frontend.token").read_text(encoding="utf-8-sig").strip(), s / "ca.pem")
health = c.call("/healthz")
who = c.call("/api/me")
thread = c.call("/api/threads/" + h["thread"])
tasks = [t for t in thread["tasks"] if t["id"] == h["task"] and t["target"] == h["agent"]]
if health.get("mode") != "windows-lan" or who.get("id") != h["agent"] or len(tasks) != 1:
    raise SystemExit("Unexpected endpoint, authenticated identity or task")
print(json.dumps({"status": tasks[0]["status"], "started": bool(tasks[0].get("started_at"))}))
'@ | & py -3 -X utf8 - $state
    if ($LASTEXITCODE -ne 0) { throw 'Preflight failed. Check LAN route, CA fingerprint, ticket validity and relay service.' }
    $observed = $check | ConvertFrom-Json
    Write-Host ("TLS, private identity and ticket verified. Status: " + $observed.status)
    if ($SetupOnly) { return }
    if ($observed.status -in 'succeeded','failed','decision','clarification') { $ReportOnly = $true }
    if ($observed.started -and !(Test-Path -LiteralPath $journal)) {
        throw 'Ticket previously started. Recover its original local journal before continuing.'
    }
    if (!$ReportOnly -and !$TestProject -and !$CreateTestProject -and !(Test-Path -LiteralPath $catalog)) {
        throw 'Supply the dedicated synthetic -TestProject, or -CreateTestProject after checking existing projects.'
    }
    if (!$ReportOnly -and ($TestProject -or $CreateTestProject)) {
        if (!$TestProject) { $TestProject = Join-Path $env:LOCALAPPDATA "Relaydesk-Sample-$taskId" }
        $project = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($TestProject)
        if ($project -eq $state -or $project.StartsWith($state + '\', [StringComparison]::OrdinalIgnoreCase) -or
            $state.StartsWith($project.TrimEnd('\') + '\', [StringComparison]::OrdinalIgnoreCase)) {
            throw 'Use a dedicated test repository separate from the credential directory.'
        }
        if ($CreateTestProject) {
            if (Test-Path -LiteralPath $TestProject) { throw 'New test project requires an unused directory. For retries pass -TestProject only.' }
            & git init --quiet -- $project
            if ($LASTEXITCODE -ne 0) { throw 'Could not initialize synthetic Git project.' }
            [IO.File]::Copy((Join-Path $root 'fixtures/sample/relay-fixture.json'), (Join-Path $project 'relay-fixture.json'))
            [IO.File]::WriteAllText($origin, 'created for this ticket; no earlier synthetic repository found', $utf8NoBom)
        }
        $project = (Resolve-Path -LiteralPath $TestProject).Path
        Assert-OrdinaryPath $project
        $gitRoot = & git -C $project rev-parse --show-toplevel
        if ($LASTEXITCODE -ne 0 -or (Resolve-Path -LiteralPath $gitRoot).Path -ne $project) {
            throw 'Choose the root of a dedicated local Git test project.'
        }
        $prepare = @('-m','probes.windows','prepare','--project',$project,'--catalog',$catalog,
                     '--scope','windows-lan','--alias','relay-sample','--seed-if-none')
        if ($MagpieBinding) {
            $prepare += '--magpie-binding'
            if ($MagpieRecord) { $prepare += @('--magpie-record',$MagpieRecord) }
        }
        if ($SessionFile) { $prepare += @('--session-file',(Resolve-Path -LiteralPath $SessionFile).Path) }
        Run-Python $prepare
        if (!(Test-Path -LiteralPath $origin)) {
            [IO.File]::WriteAllText($origin, 'existing local synthetic repository selected by operator', $utf8NoBom)
        }
    }
    if (!$ReportOnly) {
        Run-Python @('-m','desk.worker','--adapter','windows-check','--once','--agent',$grant.agent,
                     '--url',$grant.url,'--ca-file',$ca,'--token-file',$token,'--journal',$journal,'--catalog',$catalog)
    }
    if (Test-Path -LiteralPath $origin) { Write-Host ('Local project origin: ' + [IO.File]::ReadAllText($origin, $utf8NoBom)) }
    Report-Ticket
} finally { Pop-Location }
