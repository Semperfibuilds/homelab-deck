# Runs the Windows installer as a newly created standard (non-administrator) user.
# GitHub-hosted Windows runners are administrators, so this checks the "no admin needed" claim.
$ErrorActionPreference = 'Stop'
$script:fails = 0
function Pass($m) { Write-Host "PASS: $m" }
function Fail($m) { Write-Host "FAIL: $m"; $script:fails++ }

$user = 'hdstandard'
$pwPlain = 'Hd-' + [guid]::NewGuid().ToString('N') + '!9'
$pw = ConvertTo-SecureString $pwPlain -AsPlainText -Force
if (Get-LocalUser -Name $user -ErrorAction SilentlyContinue) { Remove-LocalUser -Name $user }
New-LocalUser -Name $user -Password $pw -AccountNeverExpires -PasswordNeverExpires | Out-Null
Add-LocalGroupMember -Group 'Users' -Member $user
$inAdmin = @(Get-LocalGroupMember -Group 'Administrators' | Where-Object { $_.Name -like "*\$user" }).Count -gt 0
if ($inAdmin) { Fail 'test user is an administrator' } else { Pass 'test user is not an administrator' }

$src = Join-Path $env:RUNNER_TEMP 'stduser-src'
if (Test-Path $src) { Remove-Item -Recurse -Force $src }
New-Item -ItemType Directory -Path $src | Out-Null
Copy-Item -Recurse -Force (Join-Path $env:GITHUB_WORKSPACE '*') $src
$work = Join-Path $env:RUNNER_TEMP 'stduser-work'
New-Item -ItemType Directory -Force -Path $work | Out-Null
icacls $env:RUNNER_TEMP /grant "${user}:(OI)(CI)M" | Out-Null
icacls $src /grant "${user}:(OI)(CI)RX" | Out-Null

$inner = @'
$ErrorActionPreference = 'Continue'
$log = '__WORK__\stduser.log'
("elevated=" + ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) | Set-Content $log
("user=" + [Security.Principal.WindowsIdentity]::GetCurrent().Name) | Add-Content $log
Set-Location '__SRC__'
& powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\install.ps1 -Demo -NoServe *>> $log
("install_exit=" + $LASTEXITCODE) | Add-Content $log
$state = Join-Path $env:LOCALAPPDATA 'HomelabDeck\install-state.json'
("state_exists=" + (Test-Path $state)) | Add-Content $log
if (Test-Path $state) {
  $port = (Get-Content $state -Raw | ConvertFrom-Json).port
  foreach ($p in '/', '/api/state', '/manifest.webmanifest', '/network-map') {
    try { $c = (Invoke-WebRequest -Uri "http://127.0.0.1:$port$p" -UseBasicParsing -TimeoutSec 10).StatusCode } catch { $c = 'ERR ' + $_.Exception.Message }
    ("GET $p -> $c") | Add-Content $log
  }
}
$t = Get-ScheduledTask -TaskName 'Homelab Deck' -ErrorAction SilentlyContinue
("task=" + [bool]$t) | Add-Content $log
if ($t) { ("task_runlevel=" + $t.Principal.RunLevel) | Add-Content $log; ("task_user=" + $t.Principal.UserId) | Add-Content $log }
$desk = [Environment]::GetFolderPath('Desktop')
("shortcut=" + (Test-Path (Join-Path $desk 'Homelab Deck.lnk'))) | Add-Content $log
& powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\install.ps1 -Uninstall -Purge *>> $log
("uninstall_exit=" + $LASTEXITCODE) | Add-Content $log
Start-Sleep -Seconds 12
$left = @(Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -like '*HomelabDeck*' -and $_.Name -match 'python|powershell' })
("procs_left=" + $left.Count) | Add-Content $log
("task_after=" + [bool](Get-ScheduledTask -TaskName 'Homelab Deck' -ErrorAction SilentlyContinue)) | Add-Content $log
("dir_after=" + (Test-Path (Join-Path $env:LOCALAPPDATA 'HomelabDeck'))) | Add-Content $log
'done' | Add-Content $log
'@
$inner = $inner.Replace('__WORK__', $work).Replace('__SRC__', $src)
$runner = Join-Path $work 'run-as-user.ps1'
Set-Content -Path $runner -Value $inner -Encoding UTF8

# Start the installer as the standard user. A scheduled task registered for another user
# did not start on the hosted runner, so launch the process with that user's credentials.
$cred = New-Object System.Management.Automation.PSCredential($user, $pw)
$proc = Start-Process -FilePath 'powershell.exe' -ArgumentList @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', $runner) -Credential $cred -LoadUserProfile -PassThru -WindowStyle Hidden
$log = Join-Path $work 'stduser.log'
$deadline = (Get-Date).AddMinutes(12)
while ((Get-Date) -lt $deadline) {
  if ((Test-Path $log) -and (Select-String -Path $log -Pattern '^done$' -Quiet)) { break }
  Start-Sleep -Seconds 5
}
Write-Host '----- standard user log -----'
if (Test-Path $log) { Get-Content $log } else { Write-Host '(no log)' }
if ($proc -and -not $proc.HasExited) { Stop-Process -Id $proc.Id -Force -ErrorAction SilentlyContinue }

if (-not (Test-Path $log)) { Fail 'standard-user run produced no log' }
else {
  $text = Get-Content $log -Raw
  if ($text -match 'elevated=False') { Pass 'installer ran without an elevated token' } else { Fail 'standard-user process was elevated or elevation unknown' }
  if ($text -match 'install_exit=0') { Pass 'install as standard user exit 0' } else { Fail 'install as standard user failed' }
  foreach ($p in '/', '/api/state', '/manifest.webmanifest', '/network-map') {
    if ($text -match [regex]::Escape("GET $p -> 200")) { Pass "standard user GET $p -> 200" } else { Fail "standard user GET $p did not return 200" }
  }
  if ($text -match 'task=True') { Pass 'scheduled task registered as standard user' } else { Fail 'scheduled task not registered as standard user' }
  if ($text -match 'shortcut=True') { Pass 'desktop shortcut created as standard user' } else { Fail 'desktop shortcut missing as standard user' }
  if ($text -match 'uninstall_exit=0') { Pass 'uninstall as standard user exit 0' } else { Fail 'uninstall as standard user failed' }
  if ($text -match 'procs_left=0') { Pass 'no process left after standard-user uninstall' } else { Fail 'process left after standard-user uninstall' }
  if ($text -match 'task_after=False') { Pass 'scheduled task removed as standard user' } else { Fail 'scheduled task remained after standard-user uninstall' }
}
Remove-LocalUser -Name $user -ErrorAction SilentlyContinue
if ($script:fails -eq 0) { Write-Host 'ALL CHECKS PASSED (Windows standard user)'; exit 0 }
Write-Host "$($script:fails) CHECK(S) FAILED (Windows standard user)"
exit 1
