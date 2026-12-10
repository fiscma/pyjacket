# Runs the pyjacket feasibility probe end to end. Elevated PowerShell,
# run from the unzipped bundle directory:
#   .\test-probe.ps1 [-Python C:\path\python.exe] [-Java C:\path\java.exe]
param(
    [string]$Python,
    [string]$Java
)
$ErrorActionPreference = "Stop"
$Name = "pyjacket-probe"
$Here = $PSScriptRoot
$Probe = Join-Path $Here "probe.py"
$HookTxt = Join-Path $Here "hook.txt"
$script:Failed = 0

function Check([string]$What, [bool]$Ok) {
    if ($Ok) { Write-Host "PASS  $What" } else { Write-Host "FAIL  $What" -ForegroundColor Red; $script:Failed++ }
}

function WaitFor([scriptblock]$Cond, [int]$Seconds) {
    $end = (Get-Date).AddSeconds($Seconds)
    while ((Get-Date) -lt $end) {
        if (& $Cond) { return $true }
        Start-Sleep -Milliseconds 500
    }
    return [bool](& $Cond)
}

function Svc { Get-CimInstance Win32_Service -Filter "Name='$Name'" }
function State { $s = Svc; if ($s) { $s.State } else { "" } }
function JvmPid {
    $lines = @(Get-Content $HookTxt -ErrorAction SilentlyContinue | Where-Object { $_ -match "started pid (\d+)" })
    if ($lines.Count -eq 0) { return 0 }
    [void]($lines[-1] -match "started pid (\d+)"); [int]$Matches[1]
}
function Alive([int]$ProcId) { [bool](Get-Process -Id $ProcId -ErrorAction SilentlyContinue) }
function StartedCount { @(Get-Content $HookTxt -ErrorAction SilentlyContinue | Where-Object { $_ -match "started pid" }).Count }

$admin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $admin) { throw "Run from an elevated PowerShell." }

if (-not $Python) {
    $Python = (Get-Command python.exe -ErrorAction SilentlyContinue | Where-Object { $_.Source -notmatch "WindowsApps" } | Select-Object -First 1).Source
    if (-not $Python) { throw "python.exe not found, pass -Python" }
}
Write-Host "python: $Python"

# Leftovers from an earlier run
if (Svc) {
    sc.exe stop $Name | Out-Null
    [void](WaitFor { (State) -eq "Stopped" } 40)
    & $Python $Probe uninstall | Out-Null
    [void](WaitFor { -not (Svc) } 10)
}
Remove-Item $HookTxt, (Join-Path $Here "probe.log"), (Join-Path $Here "java.out.log"), (Join-Path $Here "crash") -ErrorAction SilentlyContinue

# 1. install
$javaArgs = @(); if ($Java) { $javaArgs = @($Java) }
& $Python $Probe install @javaArgs
Check "install" ($LASTEXITCODE -eq 0 -and (Svc))

# 2. start: the actual question, does python.exe run as a SYSTEM service here
sc.exe start $Name | Out-Null
Check "service reaches Running" (WaitFor { (State) -eq "Running" } 30)
Check "JVM started" (WaitFor { (JvmPid) -gt 0 } 30)
$jvm = JvmPid
Check "working directory is the probe dir (hook.txt there)" (Test-Path $HookTxt)
Start-Sleep 3

# 3. graceful stop
sc.exe stop $Name | Out-Null
Check "service stops" (WaitFor { (State) -eq "Stopped" } 45)
$hook = Get-Content $HookTxt -Raw
Check "shutdown hook started" ($hook -match "hook started")
Check "shutdown hook finished (graceful)" ($hook -match "hook finished")
Check "JVM gone after stop" (-not (Alive $jvm))
Check "clean stop has exit code 0" ((Svc).ExitCode -eq 0)

# 4. crash propagation
$before = StartedCount
sc.exe start $Name | Out-Null
Check "restart reaches Running" (WaitFor { (State) -eq "Running" } 30)
Check "JVM started again" (WaitFor { (StartedCount) -gt $before } 30)
New-Item (Join-Path $Here "crash") -ItemType File | Out-Null
Check "crash stops the service" (WaitFor { (State) -eq "Stopped" } 30)
$s = Svc
Check "crash reported as service-specific error 1066/3 (got $($s.ExitCode)/$($s.ServiceSpecificExitCode))" ($s.ExitCode -eq 1066 -and $s.ServiceSpecificExitCode -eq 3)

# 5. orphan prevention: kill the wrapper, the JVM must die with it
$before = StartedCount
sc.exe start $Name | Out-Null
Check "third start reaches Running" (WaitFor { (State) -eq "Running" } 30)
Check "JVM started a third time" (WaitFor { (StartedCount) -gt $before } 30)
$jvm = JvmPid
$wrapper = (Svc).ProcessId
Stop-Process -Id $wrapper -Force
Check "JVM dies with killed wrapper (job object)" (WaitFor { -not (Alive $jvm) } 10)
[void](WaitFor { (State) -eq "Stopped" } 15)

# 6. uninstall
& $Python $Probe uninstall
Check "uninstall" (WaitFor { -not (Svc) } 10)

if ($script:Failed -gt 0) {
    Write-Host "`n--- probe.log ---"; Get-Content (Join-Path $Here "probe.log") -ErrorAction SilentlyContinue
    Write-Host "--- hook.txt ---"; Get-Content $HookTxt -ErrorAction SilentlyContinue
    Write-Host "--- java.out.log (tail) ---"; Get-Content (Join-Path $Here "java.out.log") -Tail 20 -ErrorAction SilentlyContinue
    Write-Host "`n$($script:Failed) check(s) failed" -ForegroundColor Red
    exit 1
}
Write-Host "`nall checks passed"
