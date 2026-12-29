# End-to-end installer test for the Windows GitHub runner. Run with Windows PowerShell 5.1:
#   powershell.exe -NoProfile -ExecutionPolicy Bypass -File tests\windows-installer-test.ps1 -SourceDir <dir> -Kind git|zip
param(
    [Parameter(Mandatory = $true)][string]$SourceDir,
    [string]$Kind = 'git'
)
$ErrorActionPreference = 'Continue'
$SourceDir = (Resolve-Path $SourceDir).Path
$script:Fails = 0
function Pass($m) { Write-Host "PASS: $m" }
function Fail($m) { Write-Host "FAIL: $m"; $script:Fails++ }
function Section($m) { Write-Host ""; Write-Host "===== $m =====" }

$InstallDir = Join-Path $env:LOCALAPPDATA 'HomelabDeck'
$StateFile = Join-Path $InstallDir 'install-state.json'
$Desktop = [Environment]::GetFolderPath('Desktop')
$Shortcut = Join-Path $Desktop 'Homelab Deck.lnk'

function Get-ResponseText([string]$Uri) {
    # Windows PowerShell 5.1 returns byte[] for application/json, so decode explicitly.
    $r = Invoke-WebRequest -Uri $Uri -UseBasicParsing -TimeoutSec 10
    if ($r.Content -is [byte[]]) { return [System.Text.Encoding]::UTF8.GetString($r.Content) }
    return [string]$r.Content
}

function Get-StatePort { return [int]((Get-Content $StateFile -Raw | ConvertFrom-Json).port) }

function Invoke-Installer([string[]]$InstallerArgs, [string]$LogFile) {
    $all = @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', (Join-Path $SourceDir 'install.ps1')) + $InstallerArgs
    Push-Location $SourceDir
    & powershell.exe @all 2>&1 | Tee-Object -FilePath $LogFile | ForEach-Object { Write-Host $_ }
    $code = $LASTEXITCODE
    Pop-Location
    return $code
}

function Test-Endpoints([int]$Port) {
    foreach ($p in '/', '/api/state', '/manifest.webmanifest', '/network-map', '/sw.js') {
        try {
            $r = Invoke-WebRequest -Uri "http://127.0.0.1:$Port$p" -UseBasicParsing -TimeoutSec 10
            if ($r.StatusCode -eq 200) { Pass "GET $p -> 200" } else { Fail "GET $p -> $($r.StatusCode)" }
        } catch { Fail "GET $p failed: $($_.Exception.Message)" }
    }
    try {
        $s = ConvertFrom-Json (Get-ResponseText "http://127.0.0.1:$Port/api/state")
        if ($s.server.demo) { Pass 'state reports demo mode' } else { Fail 'state does not report demo mode' }
        $m = ConvertFrom-Json (Get-ResponseText "http://127.0.0.1:$Port/manifest.webmanifest")
        if ($m.name -eq 'Homelab Deck' -and $m.display -eq 'standalone') { Pass 'manifest is the Homelab Deck standalone manifest' } else { Fail 'manifest content unexpected' }
    } catch { Fail "state/manifest check failed: $($_.Exception.Message)" }
}

function Get-DeckProcesses {
    $found = @{}
    Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | ForEach-Object {
        $cmd = $_.CommandLine
        $exe = $_.ExecutablePath
        if ($_.Name -match 'python|powershell') {
            if (($cmd -and $cmd -like "*$InstallDir*") -or ($exe -and $exe -like "$InstallDir*")) { $found[[int]$_.ProcessId] = $_ }
        }
    }
    $port = 0
    if ($Port) { $port = [int]$Port }
    elseif (Test-Path $StateFile) {
        try { $port = [int]((Get-Content $StateFile -Raw | ConvertFrom-Json).port) } catch { $port = 0 }
    }
    if ($true) {
        if ($port -gt 0) {
            Get-NetTCPConnection -State Listen -LocalPort $port -ErrorAction SilentlyContinue | ForEach-Object {
                $proc = Get-CimInstance Win32_Process -Filter "ProcessId = $($_.OwningProcess)" -ErrorAction SilentlyContinue
                if ($proc -and $proc.Name -match 'python') { $found[[int]$proc.ProcessId] = $proc }
            }
        }
    }
    return @($found.Values)
}

function Test-Autostart {
    $t = Get-ScheduledTask -TaskName 'Homelab Deck' -ErrorAction SilentlyContinue
    if ($t) { Pass "scheduled task exists (state $($t.State))" } else { Fail 'scheduled task missing'; return }
    $logon = @($t.Triggers | Where-Object { $_.CimClass.CimClassName -eq 'MSFT_TaskLogonTrigger' })
    if ($logon.Count -ge 1) { Pass 'scheduled task has an at-logon trigger' } else { Fail 'scheduled task has no at-logon trigger' }
    if ($t.Principal.RunLevel -eq 'Limited') { Pass 'scheduled task runs with limited (non-elevated) rights' } else { Fail "scheduled task run level is $($t.Principal.RunLevel)" }
}

function Test-Shortcut {
    if (-not (Test-Path $Shortcut)) { Fail "desktop shortcut missing ($Shortcut)"; return }
    $lnk = (New-Object -ComObject WScript.Shell).CreateShortcut($Shortcut)
    Pass "desktop shortcut exists: $Shortcut -> $($lnk.TargetPath) $($lnk.Arguments)"
    if ($lnk.Arguments -like '--app=http*') { Pass 'shortcut opens the dashboard as an app window' } else { Write-Host "NOTE: shortcut arguments: $($lnk.Arguments)" }
}

Section "Environment (Windows, source: $Kind)"
Write-Host "PowerShell: $($PSVersionTable.PSVersion) edition $($PSVersionTable.PSEdition)"
if ($PSVersionTable.PSVersion.Major -ne 5) { Fail 'test is not running under Windows PowerShell 5.x' } else { Pass 'running under Windows PowerShell 5.x' }
$elevated = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
Write-Host "Elevated/admin token: $elevated"
if ($Kind -eq 'zip') { if (Test-Path (Join-Path $SourceDir '.git')) { Fail 'zip source unexpectedly contains .git' } else { Pass 'zip source has no .git' } }
$tsPresent = [bool](Get-Command tailscale -ErrorAction SilentlyContinue) -or (Test-Path "$env:ProgramFiles\Tailscale\tailscale.exe")
Write-Host "Tailscale installed on runner: $tsPresent"

Section 'Quick start (demo mode, README command)'
$code = Invoke-Installer @('-Demo', '-NoServe') "$env:RUNNER_TEMP\install-demo.log"
if ($code -eq 0) { Pass 'installer exit code 0' } else { Fail "installer exit code $code" }
$Port = Get-StatePort
Write-Host "port: $Port"
Test-Endpoints $Port
Test-Autostart
Test-Shortcut
Get-DeckProcesses | ForEach-Object { Write-Host "proc $($_.ProcessId) $($_.Name)" }

Section 'Quick start without -NoServe and without Tailscale'
# Hide any Tailscale the runner image ships, including copies found only under Program Files.
$hidden = @()
$savedPath = $env:PATH
if ($tsPresent) {
    Write-Host 'NOTE: tailscale is installed; hiding it for this step'
    $env:PATH = (($savedPath -split ';') | Where-Object { $_ -and -not (Test-Path (Join-Path $_ 'tailscale.exe')) -and -not (Test-Path (Join-Path $_ 'tailscale.cmd')) }) -join ';'
    foreach ($c in @("$env:ProgramFiles\Tailscale", "${env:ProgramFiles(x86)}\Tailscale")) {
        if ($c -and (Test-Path $c)) {
            $dest = "$c.ci-hidden"
            Rename-Item -Path $c -NewName (Split-Path $dest -Leaf)
            $hidden += ,@($dest, $c)
            Write-Host "hid $c"
        }
    }
}
$code = Invoke-Installer @('-Demo') "$env:RUNNER_TEMP\install-nots.log"
if ($code -eq 0) { Pass 'installer without Tailscale exit code 0' } else { Fail "installer without Tailscale exit code $code" }
if (Select-String -Path "$env:RUNNER_TEMP\install-nots.log" -Pattern 'Tailscale not found' -Quiet) { Pass 'warns that Tailscale is not installed' } else { Fail "no 'Tailscale not found' warning" }
if (Select-String -Path "$env:RUNNER_TEMP\install-nots.log" -Pattern 'Open:\s+http://127\.0\.0\.1:' -Quiet) { Pass 'prints local URL when Tailscale is missing' } else { Fail 'did not print local URL' }
Test-Endpoints (Get-StatePort)
foreach ($pair in $hidden) { Rename-Item -Path $pair[0] -NewName (Split-Path $pair[1] -Leaf) }
$env:PATH = $savedPath

Section 'Update'
$code = Invoke-Installer @('-Update', '-NoServe') "$env:RUNNER_TEMP\update.log"
if ($code -eq 0) { Pass 'update exit code 0' } else { Fail "update exit code $code" }
Test-Endpoints (Get-StatePort)
Test-Autostart

Section 'Uninstall'
$code = Invoke-Installer @('-Uninstall', '-Purge') "$env:RUNNER_TEMP\uninstall.log"
if ($code -eq 0) { Pass 'uninstall exit code 0' } else { Fail "uninstall exit code $code" }
Start-Sleep -Seconds 12
$left = Get-DeckProcesses
if ($left.Count -eq 0) { Pass 'no Homelab Deck process after uninstall' } else { Fail 'process still running after uninstall'; $left | ForEach-Object { Write-Host "  $($_.ProcessId) $($_.Name) $($_.CommandLine)" } }
$answers = $false
try { if ((Invoke-WebRequest -Uri "http://127.0.0.1:$Port/api/health" -UseBasicParsing -TimeoutSec 5).StatusCode -eq 200) { $answers = $true } } catch {}
if ($answers) { Fail 'dashboard still answers after uninstall' } else { Pass 'dashboard no longer answers after uninstall' }
if (Get-ScheduledTask -TaskName 'Homelab Deck' -ErrorAction SilentlyContinue) { Fail 'scheduled task still present after uninstall' } else { Pass 'scheduled task removed' }
if (Test-Path $Shortcut) { Fail 'shortcut still present after uninstall' } else { Pass 'shortcut removed' }
if (Test-Path $InstallDir) { Fail 'install dir still present after -Purge' } else { Pass 'install dir removed by -Purge' }

Section 'Tailscale Serve with a fake tailscale (443 used by another Funnel)'
$fake = Join-Path $env:RUNNER_TEMP 'fakebin'
New-Item -ItemType Directory -Force -Path $fake | Out-Null
$serveState = Join-Path $fake 'serve.json'
$fakePy = Join-Path $fake 'fake_tailscale.py'
@'
import json, sys, os
s = os.environ["FAKE_SERVE_STATE"]
a = sys.argv[1:]
def load():
    return json.load(open(s))
if a[:2] == ["status", "--json"]:
    print('{"Self":{"DNSName":"ci-host.example.ts.net.","HostName":"ci-host"},"Peer":{}}')
elif a[:2] == ["serve", "status"]:
    sys.stdout.write(open(s).read())
elif a[:2] == ["serve", "--bg"]:
    port = a[2].split("=", 1)[1]; target = a[3]
    cfg = load()
    cfg.setdefault("Web", {})["ci-host.example.ts.net:" + port] = {"Handlers": {"/": {"Proxy": target}}}
    cfg.setdefault("TCP", {})[port] = {"HTTPS": True}
    json.dump(cfg, open(s, "w"))
    print("Serve started")
elif len(a) >= 3 and a[0] == "serve" and a[2] == "off":
    port = a[1].split("=", 1)[1]
    cfg = load()
    cfg.get("Web", {}).pop("ci-host.example.ts.net:" + port, None)
    cfg.get("TCP", {}).pop(port, None)
    json.dump(cfg, open(s, "w"))
'@ | Set-Content -Path $fakePy -Encoding ASCII
$py = (Get-Command python -ErrorAction SilentlyContinue).Source
"@echo off`r`n`"$py`" `"$fakePy`" %*" | Set-Content -Path (Join-Path $fake 'tailscale.cmd') -Encoding ASCII
$env:FAKE_SERVE_STATE = $serveState
'{"TCP":{"443":{"HTTPS":true}},"Web":{"ci-host.example.ts.net:443":{"Handlers":{"/":{"Proxy":"http://127.0.0.1:31415"}}}},"AllowFunnel":{"ci-host.example.ts.net:443":true}}' | Set-Content -Path $serveState -Encoding ASCII
$oldPath = $env:PATH
$env:PATH = "$fake;$oldPath"
$code = Invoke-Installer @('-Demo') "$env:RUNNER_TEMP\install-serve.log"
if ($code -eq 0) { Pass 'install with fake tailscale exit code 0' } else { Fail "install with fake tailscale exit code $code" }
$cfg = Get-Content $serveState -Raw | ConvertFrom-Json
Write-Host ($cfg | ConvertTo-Json -Depth 8)
$p443 = $cfg.Web.'ci-host.example.ts.net:443'.Handlers.'/'.Proxy
$p8443 = $cfg.Web.'ci-host.example.ts.net:8443'.Handlers.'/'.Proxy
if ($p443 -eq 'http://127.0.0.1:31415' -and $p8443 -like 'http://127.0.0.1:*' -and $cfg.AllowFunnel.'ci-host.example.ts.net:443') { Pass '443 Funnel route untouched and dashboard served on 8443' } else { Fail 'Serve config wrong (expected 443 untouched, 8443 -> dashboard)' }
if (Select-String -Path "$env:RUNNER_TEMP\install-serve.log" -Pattern 'https://ci-host.example.ts.net:8443/' -Quiet) { Pass 'prints https URL on port 8443' } else { Fail 'did not print https://ci-host.example.ts.net:8443/' }
Test-Endpoints (Get-StatePort)
$code = Invoke-Installer @('-Uninstall', '-Purge') "$env:RUNNER_TEMP\uninstall-serve.log"
$cfg = Get-Content $serveState -Raw | ConvertFrom-Json
$p443 = $cfg.Web.'ci-host.example.ts.net:443'.Handlers.'/'.Proxy
$has8443 = [bool]($cfg.Web.PSObject.Properties.Name -contains 'ci-host.example.ts.net:8443')
if ($p443 -eq 'http://127.0.0.1:31415' -and -not $has8443) { Pass 'uninstall removed only its own 8443 route' } else { Fail 'uninstall Serve cleanup wrong'; Write-Host ($cfg | ConvertTo-Json -Depth 8) }
$env:PATH = $oldPath
Start-Sleep -Seconds 12
$left = Get-DeckProcesses
if ($left.Count -eq 0) { Pass 'no process after final uninstall' } else { Fail 'process left after final uninstall' }

Write-Host ''
if ($script:Fails -eq 0) { Write-Host "ALL CHECKS PASSED (Windows, $Kind)"; exit 0 }
Write-Host "$($script:Fails) CHECK(S) FAILED (Windows, $Kind)"
exit 1
