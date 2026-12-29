<#
.SYNOPSIS
  Homelab Deck installer for Windows (current user, no admin needed).

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File .\install.ps1
  powershell -ExecutionPolicy Bypass -File .\install.ps1 -Demo
  powershell -ExecutionPolicy Bypass -File .\install.ps1 -Update
  powershell -ExecutionPolicy Bypass -File .\install.ps1 -Uninstall
  powershell -ExecutionPolicy Bypass -File .\install.ps1 -Uninstall -Purge

Publishes the dashboard to your tailnet with Tailscale Serve over HTTPS (never Funnel).
An existing Serve or Funnel configuration on a port is never overwritten.
#>
param(
    [switch]$Demo,
    [switch]$Update,
    [switch]$Uninstall,
    [switch]$Purge,
    [switch]$NoServe,
    [int]$Port = 0
)
$ErrorActionPreference = 'Continue'
$SrcDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$InstallDir = Join-Path $env:LOCALAPPDATA 'HomelabDeck'
$DataDir = Join-Path $InstallDir 'data'
$ConfigFile = Join-Path $InstallDir 'config.json'
$StateFile = Join-Path $InstallDir 'install-state.json'
$Runner = Join-Path $InstallDir 'run-homelab-deck.ps1'
$TaskName = 'Homelab Deck'

function Info($m) { Write-Host "==> $m" -ForegroundColor Magenta }
function Warn($m) { Write-Host "WARN $m" -ForegroundColor Yellow }

function Find-Python {
    $candidates = @()
    $candidates += Get-ChildItem (Join-Path $env:LOCALAPPDATA 'Programs\Python') -Directory -ErrorAction SilentlyContinue |
        Sort-Object Name -Descending | ForEach-Object { Join-Path $_.FullName 'python.exe' }
    foreach ($c in @('py', 'python', 'python3')) {
        $cmd = Get-Command $c -ErrorAction SilentlyContinue
        if ($cmd -and $cmd.Source -notmatch 'WindowsApps') { $candidates += $cmd.Source }
    }
    foreach ($c in $candidates) {
        if (Test-Path $c) {
            try {
                $v = & $c -c "import sys; print(sys.version_info[0]*100+sys.version_info[1])" 2>$null
                if ([int]$v -ge 309) { return $c }
            } catch {}
        }
    }
    return $null
}

function Find-Tailscale {
    $cmd = Get-Command tailscale -ErrorAction SilentlyContinue
    if ($cmd) { return $cmd.Source }
    foreach ($c in @("$env:ProgramFiles\Tailscale\tailscale.exe", "${env:ProgramFiles(x86)}\Tailscale\tailscale.exe")) {
        if ($c -and (Test-Path $c)) { return $c }
    }
    return $null
}

function Test-PortFree([int]$p) {
    $l = Get-NetTCPConnection -State Listen -LocalPort $p -ErrorAction SilentlyContinue
    return -not $l
}

function Read-Json($path) {
    if (Test-Path $path) {
        try { return Get-Content $path -Raw | ConvertFrom-Json } catch { return $null }
    }
    return $null
}

function Write-Json($path, $obj) {
    ($obj | ConvertTo-Json -Depth 8) | Set-Content -Path $path -Encoding UTF8
}

function Get-DeckProcesses {
    # The server is launched as "python server.py" with the deck folder as its working directory,
    # so its command line does not contain the install folder. Match the launcher by command line,
    # the server by executable path under the install folder, and whatever is listening on our port.
    $found = @{}
    Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | ForEach-Object {
        $cmd = $_.CommandLine
        $exe = $_.ExecutablePath
        if (($cmd -and $cmd -like "*$InstallDir*") -or ($exe -and $exe -like "$InstallDir*")) {
            if ($_.Name -match 'python|powershell') { $found[[int]$_.ProcessId] = $_ }
        }
    }
    $state = Read-Json $StateFile
    if ($state -and $state.port) {
        Get-NetTCPConnection -State Listen -LocalPort ([int]$state.port) -ErrorAction SilentlyContinue | ForEach-Object {
            $proc = Get-CimInstance Win32_Process -Filter "ProcessId = $($_.OwningProcess)" -ErrorAction SilentlyContinue
            if ($proc -and $proc.Name -match 'python') {
                $exe = $proc.ExecutablePath
                $cmd = $proc.CommandLine
                if (($exe -and $exe -like "$InstallDir*") -or ($cmd -and $cmd -like '*server.py*')) { $found[[int]$proc.ProcessId] = $proc }
            }
        }
    }
    return @($found.Values)
}

function Stop-Deck {
    Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    Get-DeckProcesses | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
    # Give Windows a moment to release file handles in the deck folder.
    for ($i = 0; $i -lt 20; $i++) {
        $left = @(Get-DeckProcesses)
        if ($left.Count -eq 0) { break }
        Start-Sleep -Milliseconds 250
    }
    Start-Sleep -Milliseconds 500
}

function Remove-DeckFolder([string]$path) {
    if (-not (Test-Path $path)) { return }
    for ($i = 0; $i -lt 10; $i++) {
        try {
            Remove-Item $path -Recurse -Force -ErrorAction Stop
            if (-not (Test-Path $path)) { return }
        } catch {
            Start-Sleep -Milliseconds 500
        }
    }
    if (Test-Path $path) { Remove-Item $path -Recurse -Force }
}

function Get-ServeConfig($ts) {
    try { return (& $ts serve status --json 2>$null | Out-String | ConvertFrom-Json) } catch { return $null }
}

function Get-PortEntry($cfg, [int]$hp) {
    if (-not $cfg -or -not $cfg.Web) { return $null }
    foreach ($prop in $cfg.Web.PSObject.Properties) {
        if ($prop.Name -match ":$hp$") { return [pscustomobject]@{ HostPort = $prop.Name; Value = $prop.Value } }
    }
    return $null
}

# ---------------- uninstall ----------------
if ($Uninstall) {
    Info "Stopping Homelab Deck"
    Stop-Deck
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction SilentlyContinue
    $state = Read-Json $StateFile
    $ts = Find-Tailscale
    if ($state -and $state.https_port -and $ts) {
        $cfg = Get-ServeConfig $ts
        $entry = Get-PortEntry $cfg ([int]$state.https_port)
        if ($entry -and $entry.Value.Handlers.'/'.Proxy -eq "http://127.0.0.1:$($state.port)") {
            Info "Removing Tailscale Serve route on HTTPS port $($state.https_port)"
            & $ts serve --https=$($state.https_port) off 2>&1 | Out-Null
        }
    }
    $desktop = [Environment]::GetFolderPath('Desktop')
    Remove-Item (Join-Path $desktop 'Homelab Deck.lnk') -ErrorAction SilentlyContinue
    Remove-Item (Join-Path $env:APPDATA 'Microsoft\Windows\Start Menu\Programs\Homelab Deck.lnk') -ErrorAction SilentlyContinue
    if ($Purge) {
        Remove-DeckFolder $InstallDir
        Info 'Removed program, config and data.'
    } else {
        Remove-DeckFolder (Join-Path $InstallDir 'deck')
        Remove-Item $Runner -ErrorAction SilentlyContinue
        Info "Removed program and autostart. Config and data kept in $InstallDir (use -Purge to delete)."
    }
    exit 0
}

# ---------------- install / update ----------------
if ($Update -and (Test-Path (Join-Path $SrcDir '.git')) -and (Get-Command git -ErrorAction SilentlyContinue)) {
    $branch = (git -C $SrcDir rev-parse --abbrev-ref HEAD 2>$null | Out-String).Trim()
    if ($branch -and $branch -ne 'HEAD') {
        Info 'Updating source from git'
        git -C $SrcDir pull --ff-only
        if ($LASTEXITCODE -ne 0) { Warn 'git pull failed; continuing with the files in this folder' }
    } else {
        Info 'Source is not on a git branch; updating from the files in this folder'
    }
}
if (-not (Test-Path (Join-Path $SrcDir 'deck\server.py'))) { throw 'Run this script from the Homelab Deck folder.' }

$Py = Find-Python
if (-not $Py) {
    if (Get-Command winget -ErrorAction SilentlyContinue) {
        Info 'Python 3 not found. Installing Python 3.13 for the current user with winget...'
        winget install --id Python.Python.3.13 --scope user -e --accept-source-agreements --accept-package-agreements
        $Py = Find-Python
    }
    if (-not $Py) { throw 'Python 3.9+ is required. Install it from https://www.python.org/downloads/ (tick "Add python.exe to PATH"), then run this again.' }
}
Info "Using Python: $Py"

Stop-Deck
New-Item -ItemType Directory -Force -Path $InstallDir, $DataDir | Out-Null
Info "Copying files to $InstallDir"
$deckDst = Join-Path $InstallDir 'deck'
if (Test-Path $deckDst) { Remove-DeckFolder $deckDst }
Copy-Item (Join-Path $SrcDir 'deck') $deckDst -Recurse
Copy-Item (Join-Path $SrcDir 'theonefile-networkening.html') (Join-Path $InstallDir 'theonefile-networkening.html') -Force
Copy-Item $MyInvocation.MyCommand.Path (Join-Path $InstallDir 'install.ps1') -Force

& $Py -m pip install --user --quiet --disable-pip-version-check psutil 2>&1 | Out-Null
if ((& $Py -c "import psutil; print('ok')" 2>$null) -eq 'ok') { Info 'psutil OK' } else { Warn 'psutil not installed; local stats may be limited.' }

if (-not (Test-Path $ConfigFile)) {
    $example = Join-Path $SrcDir 'config.example.json'
    if (Test-Path $example) { Copy-Item $example $ConfigFile } else { '{}' | Set-Content $ConfigFile }
    Info "Created config $ConfigFile"
}
$cfg = Read-Json $ConfigFile
if (-not $cfg) { $cfg = [pscustomobject]@{} }
if ($Demo) {
    $cfg | Add-Member -NotePropertyName demo -NotePropertyValue $true -Force
    Info 'Demo mode enabled (fake sample data)'
}

$state = Read-Json $StateFile
$chosen = 0
if ($Port -gt 0) { $chosen = $Port }
elseif ($state -and $state.port -and (Test-PortFree ([int]$state.port))) { $chosen = [int]$state.port }
if ($chosen -eq 0) {
    foreach ($p in 8787..8837) { if (Test-PortFree $p) { $chosen = $p; break } }
}
if ($chosen -eq 0) { throw 'No free local port found between 8787 and 8837.' }
$cfg | Add-Member -NotePropertyName port -NotePropertyValue $chosen -Force
Write-Json $ConfigFile $cfg
Info "Local port: $chosen (bound to 127.0.0.1 only)"

$PyW = Join-Path (Split-Path -Parent $Py) 'pythonw.exe'
if (-not (Test-Path $PyW)) { $PyW = $Py }
$runnerText = @'
# Homelab Deck launcher (started at logon by the scheduled task 'Homelab Deck').
$InstallDir = '__INSTALL_DIR__'
$env:DATA_DIR = '__DATA_DIR__'
$env:HOMELAB_DECK_CONFIG = '__CONFIG__'
$env:BIND_HOST = '127.0.0.1'
$env:BIND_PORT = '__PORT__'
$env:PYTHONUNBUFFERED = '1'
$log = Join-Path $InstallDir 'homelab-deck.log'
Set-Location (Join-Path $InstallDir 'deck')
while ($true) {
    if ((Test-Path $log) -and ((Get-Item $log).Length -gt 5MB)) { Move-Item -Force $log ($log + '.1') }
    "$(Get-Date -Format s) starting" | Out-File -Append -Encoding utf8 $log
    $p = Start-Process -FilePath '__PYW__' -ArgumentList 'server.py' -WorkingDirectory (Join-Path $InstallDir 'deck') -WindowStyle Hidden -PassThru -Wait
    "$(Get-Date -Format s) server exited (code $($p.ExitCode)); restarting in 10s" | Out-File -Append -Encoding utf8 $log
    Start-Sleep -Seconds 10
}
'@
$runnerText = $runnerText.Replace('__INSTALL_DIR__', $InstallDir).Replace('__DATA_DIR__', $DataDir).Replace('__CONFIG__', $ConfigFile).Replace('__PORT__', "$chosen").Replace('__PYW__', $PyW)
$runnerText | Set-Content -Path $Runner -Encoding UTF8

$action = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$Runner`"" -WorkingDirectory $InstallDir
$trigger = New-ScheduledTaskTrigger -AtLogOn -User "$env:USERDOMAIN\$env:USERNAME"
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable `
    -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew -Hidden
$principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType Interactive -RunLevel Limited
Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Settings $settings -Principal $principal `
    -Description 'Homelab Deck dashboard (local only; tailnet HTTPS via Tailscale Serve)' -Force | Out-Null
Start-ScheduledTask -TaskName $TaskName
Info 'Autostart: scheduled task "Homelab Deck" (at logon)'

$healthy = $false
for ($i = 0; $i -lt 30; $i++) {
    Start-Sleep -Seconds 1
    try { if ((Invoke-WebRequest -Uri "http://127.0.0.1:$chosen/api/health" -UseBasicParsing -TimeoutSec 3).StatusCode -eq 200) { $healthy = $true; break } } catch {}
}
if (-not $healthy) {
    # The logon task can fail to start the dashboard immediately (for example when it cannot attach to the session).
    # Start the same launcher directly so the install still leaves a running dashboard.
    Warn 'Scheduled task did not start the dashboard; starting it directly.'
    Start-Process -FilePath 'powershell.exe' -ArgumentList "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$Runner`"" -WorkingDirectory $InstallDir -WindowStyle Hidden | Out-Null
    for ($i = 0; $i -lt 30; $i++) {
        Start-Sleep -Seconds 1
        try { if ((Invoke-WebRequest -Uri "http://127.0.0.1:$chosen/api/health" -UseBasicParsing -TimeoutSec 3).StatusCode -eq 200) { $healthy = $true; break } } catch {}
    }
}
if ($healthy) { Info "Dashboard is running locally: http://127.0.0.1:$chosen" } else { Warn "Dashboard did not answer yet. See $InstallDir\homelab-deck.log" }

$url = "http://127.0.0.1:$chosen"
$httpsPort = $null
$ts = Find-Tailscale
if ($NoServe) {
    Info 'Skipping Tailscale Serve (-NoServe)'
} elseif (-not $ts) {
    Warn 'Tailscale not found. Install it from https://tailscale.com/download to reach the dashboard from phones.'
} else {
    Info 'Publishing to your tailnet with Tailscale Serve (tailnet only, never Funnel)'
    $serve = Get-ServeConfig $ts
    foreach ($hp in 443, 8443, 10000) {
        $entry = Get-PortEntry $serve $hp
        $handlers = if ($entry) { $entry.Value.Handlers } else { $null }
        $names = if ($handlers) { @($handlers.PSObject.Properties.Name) } else { @() }
        $tcpUsed = $false
        if ($serve -and $serve.TCP) { $tcpUsed = [bool]($serve.TCP.PSObject.Properties.Name -contains "$hp") }
        $funnelOn = $false
        if ($serve -and $serve.AllowFunnel -and $entry) { $funnelOn = [bool]$serve.AllowFunnel.($entry.HostPort) }
        if ($names.Count -eq 0 -and -not $tcpUsed) {
            $out = & $ts serve --bg --https=$hp "http://127.0.0.1:$chosen" 2>&1 | Out-String
            if ($LASTEXITCODE -eq 0) { $httpsPort = $hp; break }
            Warn "tailscale serve failed on $hp`: $out"
            if ($out -match 'denied|administrator|permission') { Warn 'Try running this PowerShell as Administrator once, or ask your Tailscale admin to allow Serve.' }
            if ($out -match 'cert|HTTPS') { Warn 'Enable HTTPS certificates: Tailscale admin console > DNS > HTTPS Certificates > Enable.' }
            break
        }
        if ($names.Count -eq 1 -and $names[0] -eq '/' -and $handlers.'/'.Proxy -eq "http://127.0.0.1:$chosen" -and -not $funnelOn) {
            $httpsPort = $hp; break
        }
    }
    if (-not $httpsPort) { Warn 'No free Tailscale Serve HTTPS port (443, 8443, 10000) or Serve failed. Existing Serve/Funnel settings were left untouched.' }
    if ($httpsPort) {
        $dns = ''
        try { $dns = ((& $ts status --json | Out-String | ConvertFrom-Json).Self.DNSName).TrimEnd('.') } catch {}
        if ($dns) {
            if ($httpsPort -eq 443) { $url = "https://$dns/" } else { $url = "https://$dns`:$httpsPort/" }
        }
    }
}

Write-Json $StateFile ([pscustomobject]@{ port = $chosen; https_port = $httpsPort; url = $url })

# Desktop shortcut: Edge app window when Edge exists, otherwise default browser.
$desktop = [Environment]::GetFolderPath('Desktop')
$lnkPath = Join-Path $desktop 'Homelab Deck.lnk'
$icon = Join-Path $InstallDir 'deck\static\icons\homelab-deck.ico'
$edge = @("${env:ProgramFiles(x86)}\Microsoft\Edge\Application\msedge.exe", "$env:ProgramFiles\Microsoft\Edge\Application\msedge.exe") | Where-Object { $_ -and (Test-Path $_) } | Select-Object -First 1
$ws = New-Object -ComObject WScript.Shell
$lnk = $ws.CreateShortcut($lnkPath)
if ($edge) {
    $lnk.TargetPath = $edge
    $lnk.Arguments = "--app=$url"
} else {
    $lnk.TargetPath = $url
}
$lnk.IconLocation = "$icon,0"
$lnk.Description = 'Homelab Deck'
$lnk.Save()

Write-Host ''
Write-Host '============================================================'
Write-Host ' Homelab Deck is ready'
Write-Host " Open:      $url"
Write-Host " Local:     http://127.0.0.1:$chosen"
Write-Host " Shortcut:  $lnkPath"
Write-Host " Config:    $ConfigFile"
Write-Host ' Update:    powershell -ExecutionPolicy Bypass -File .\install.ps1 -Update'
Write-Host ' Remove:    powershell -ExecutionPolicy Bypass -File .\install.ps1 -Uninstall'
Write-Host '============================================================'
