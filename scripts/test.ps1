#Requires -RunAsAdministrator
<#
Integration test of the pyjacket CLI against the real Service Control Manager:
  - install registers the service, recovery actions and event source
  - stop runs the JVM's shutdown hooks
  - restart works, and the previous output log is rotated
  - a JVM crash is reported as a service failure and SCM restarts it
  - killing the wrapper doesn't leave an orphaned java.exe
  - status shows the stored launch configuration
  - --started-pattern ends startup logging at the matching console line
  - uninstall removes the service and the event source

Expects pyjacket.py and hook.jar next to this script. Needs a Python 3 and a
Java runtime: pass -Python and -Java if python.exe or java.exe isn't on PATH
(and, for java, JAVA_HOME isn't set). Run it from an elevated PowerShell.
#>
param(
    [string]$Python = "",
    [string]$Java = "",
    [string]$WorkDir = "C:\pyjacket-test",
    [string]$ServiceName = "pyjacket-test"
)

$ErrorActionPreference = "Stop"
$failed = 0
$PyScript = Join-Path $WorkDir "pyjacket.py"
$outLog = Join-Path $WorkDir "$ServiceName.out.log"
$ForeignName = "$ServiceName-foreign"
$WarnDir = Join-Path $env:USERPROFILE "pyjacket-warn-test"
$sourceKey = "HKLM:\SYSTEM\CurrentControlSet\Services\EventLog\Application\$ServiceName"
$BadName = "$ServiceName-bad"
$badSourceKey = "HKLM:\SYSTEM\CurrentControlSet\Services\EventLog\Application\$BadName"

function Check([string]$what, [bool]$ok) {
    if ($ok) { Write-Host "PASS  $what" -ForegroundColor Green }
    else { Write-Host "FAIL  $what" -ForegroundColor Red; $script:failed++ }
}

# Runs pyjacket.py the way the service does (python -I). Native stderr must
# not abort the script under ErrorActionPreference Stop, so relax it here and
# hand back text and code.
function PyjacketAt([string]$Script, [string[]]$CliArgs) {
    $saved = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        $text = & $PythonPath -I $Script @CliArgs 2>&1 | ForEach-Object { "$_" }
        $code = $LASTEXITCODE
    }
    finally { $ErrorActionPreference = $saved }
    [pscustomobject]@{ Code = $code; Text = (@($text) -join "`n") }
}

function Pyjacket([string[]]$CliArgs) { PyjacketAt $PyScript $CliArgs }

function ScExe([string[]]$CliArgs) {
    $saved = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try { $text = & sc.exe @CliArgs 2>&1 | ForEach-Object { "$_" } }
    finally { $ErrorActionPreference = $saved }
    @($text) -join "`n"
}

function Marker {
    $file = Join-Path $WorkDir "hook.txt"
    if (Test-Path $file) { @(Get-Content $file) } else { @() }
}

function OutLines {
    if (Test-Path $outLog) { @(Get-Content $outLog) } else { @() }
}

function IndexOfLine([string[]]$Lines, [string]$Pattern, [int]$From = 0) {
    for ($i = $From; $i -lt $Lines.Count; $i++) {
        if ($Lines[$i] -match $Pattern) { return $i }
    }
    return -1
}

function LastIndexOfLine([string[]]$Lines, [string]$Pattern) {
    for ($i = $Lines.Count - 1; $i -ge 0; $i--) {
        if ($Lines[$i] -match $Pattern) { return $i }
    }
    return -1
}

# Lines of the log from the last "JVM starting" marker on, i.e. the latest run.
function LastRunLines {
    $lines = @(OutLines)
    $i = LastIndexOfLine $lines "pyjacket: JVM starting"
    if ($i -lt 0) { return }
    $lines[$i..($lines.Count - 1)]
}

function TickNumbers([string[]]$Lines) {
    foreach ($l in $Lines) {
        if ($l -match "^tick (\d+)$") { [int]$Matches[1] }
    }
}

function IsContiguous([int[]]$Numbers) {
    for ($i = 1; $i -lt $Numbers.Count; $i++) {
        if ($Numbers[$i] -ne $Numbers[$i - 1] + 1) { return $false }
    }
    return $true
}

# Seconds between the wrapper's "JVM starting" marker (whole seconds) and the
# app's own "started pid" record in hook.txt. $null if either is missing.
function StartDelay {
    $hookLine = @(Marker | Where-Object { $_ -match "started pid" }) | Select-Object -Last 1
    $startLine = @(OutLines | Where-Object { $_ -match "JVM starting" }) | Select-Object -Last 1
    if (-not $hookLine -or -not $startLine) { return $null }
    $hookTime = (($hookLine -split " ")[0]) -replace "(\.\d{3})\d*", '$1'
    $m = [regex]::Match($startLine, "JVM starting (\S+) ---")
    if (-not $m.Success) { return $null }
    $delta = [datetimeoffset]::Parse($hookTime) - [datetimeoffset]::Parse($m.Groups[1].Value)
    return $delta.TotalSeconds
}

function LastJavaPid {
    $line = @(Marker | Where-Object { $_ -match "started pid (\d+)" }) | Select-Object -Last 1
    if ($line -match "started pid (\d+)") { [int]$Matches[1] }
}

function WaitFor([scriptblock]$Cond, [int]$Seconds) {
    $end = (Get-Date).AddSeconds($Seconds)
    while ((Get-Date) -lt $end) {
        if (& $Cond) { return $true }
        Start-Sleep -Milliseconds 500
    }
    return $false
}

function ServiceExists { [bool](Get-Service $ServiceName -ErrorAction SilentlyContinue) }

function Cleanup {
    if (Get-Service $ForeignName -ErrorAction SilentlyContinue) {
        ScExe @("delete", $ForeignName) | Out-Null
    }
    if (Get-Service $BadName -ErrorAction SilentlyContinue) {
        ScExe @("delete", $BadName) | Out-Null
    }
    if (Test-Path $badSourceKey) { Remove-Item $badSourceKey -Force -ErrorAction SilentlyContinue }
    if (ServiceExists) {
        $r = Pyjacket @("uninstall", $ServiceName)
        if ($r.Code -ne 0) {
            ScExe @("stop", $ServiceName) | Out-Null
            Start-Sleep 3
            ScExe @("delete", $ServiceName) | Out-Null
        }
    }
    if (Test-Path $sourceKey) { Remove-Item $sourceKey -Force -ErrorAction SilentlyContinue }
    Remove-Item $WarnDir -Recurse -Force -ErrorAction SilentlyContinue
}

# --- setup ---------------------------------------------------------------
$JavaPath = if ($Java) { (Resolve-Path $Java).Path }
elseif ($env:JAVA_HOME -and (Test-Path (Join-Path $env:JAVA_HOME "bin\java.exe"))) { (Resolve-Path (Join-Path $env:JAVA_HOME "bin\java.exe")).Path }
else { (Get-Command java -ErrorAction Stop).Source }
Write-Host "java: $JavaPath"
$PythonPath = if ($Python) { (Resolve-Path $Python).Path }
else { (Get-Command python.exe -ErrorAction Stop | Where-Object { $_.Source -notmatch "WindowsApps" } | Select-Object -First 1).Source }
if (-not $PythonPath) { throw "python.exe not found, pass -Python" }
Write-Host "python: $PythonPath"
New-Item -ItemType Directory -Force $WorkDir | Out-Null
Copy-Item (Join-Path $PSScriptRoot "pyjacket.py"), (Join-Path $PSScriptRoot "hook.jar") $WorkDir -Force
Cleanup
Remove-Item (Join-Path $WorkDir "hook.txt"), (Join-Path $WorkDir "crash"), "$outLog*" -ErrorAction SilentlyContinue

$testStart = Get-Date
try {
    # --- 0. install ------------------------------------------------------
    Write-Host "`n0. install"
    $r = Pyjacket @("install", "--name", $ServiceName, "--jar", (Join-Path $WorkDir "hook.jar"),
        "--java", $JavaPath, "--stop-timeout", "30s", "--startup-window", "20s", "--start", "manual",
        "--description", "pyjacket integration test",
        "--jvm-opt", "-Dpyjacket.test=hello world", "--", "alpha", "beta gamma")
    Check "install succeeded" ($r.Code -eq 0)
    if ($r.Code -ne 0) { Write-Host $r.Text }
    Check "service registered" (ServiceExists)
    $again = Pyjacket @("install", "--name", $ServiceName, "--jar", (Join-Path $WorkDir "hook.jar"), "--java", $JavaPath)
    Check "second install is refused" ($again.Code -ne 0)
    Check "no profile warning for a script outside the user profile" (-not ($again.Text -match "warning: pyjacket\.py is inside"))
    $bin = ScExe @("qc", $ServiceName)
    Check "binary path is python -I pyjacket.py run" ($bin -match "-I .*pyjacket\.py.* run --name")
    Check "event source registered" (Test-Path $sourceKey)
    $failure = ScExe @("qfailure", $ServiceName)
    Check "recovery action is restart" ($failure -match "RESTART")
    $cim = Get-CimInstance Win32_Service -Filter "Name='$ServiceName'"
    Check "start type is manual" ($cim.StartMode -eq "Manual")
    $st = Pyjacket @("status", $ServiceName)
    Check "status exits 0" ($st.Code -eq 0)
    Check "status shows stopped" ($st.Text -match "stopped")
    Check "status shows the jar" ($st.Text.Contains((Join-Path $WorkDir "hook.jar")))
    Check "status shows the app args" ($st.Text.Contains("beta gamma"))
    Check "status shows the startup window" ($st.Text -match "startup log:\s+20s")
    Check "status shows the jvm opt" ($st.Text.Contains("-Dpyjacket.test=hello world"))

    # A copy of the script inside the user profile makes install warn (the
    # install itself is refused: the service exists).
    if ($env:USERPROFILE) {
        New-Item -ItemType Directory -Force $WarnDir | Out-Null
        Copy-Item $PyScript $WarnDir -Force
        $warn = PyjacketAt (Join-Path $WarnDir "pyjacket.py") @("install", "--name", $ServiceName,
            "--jar", (Join-Path $WorkDir "hook.jar"), "--java", $JavaPath)
        Check "install warns about pyjacket.py inside the user profile" ($warn.Text -match "warning: pyjacket\.py is inside a user profile")
        Check "the profile copy did not touch the service" ((Pyjacket @("status", $ServiceName)).Text -match "stopped")
    }

    # Services that aren't ours are left alone.
    ScExe @("create", $ForeignName, "binPath=", "$env:SystemRoot\System32\cmd.exe", "start=", "demand") | Out-Null
    $f = Pyjacket @("stop", $ForeignName)
    Check "stop refuses a foreign service" (($f.Code -ne 0) -and ($f.Text -match "not a pyjacket service"))
    $f = Pyjacket @("uninstall", $ForeignName)
    Check "uninstall refuses a foreign service" (($f.Code -ne 0) -and ($f.Text -match "not a pyjacket service"))
    $f = Pyjacket @("status", $ForeignName)
    Check "status shows a foreign service's binary path" (($f.Code -eq 0) -and ($f.Text -match "binary path:"))
    ScExe @("delete", $ForeignName) | Out-Null
    Check "usage error exits 2" ((Pyjacket @("stop")).Code -eq 2)

    # --- 1. graceful stop ------------------------------------------------
    Write-Host "`n1. graceful stop"
    $r = Pyjacket @("start", $ServiceName)
    Check "start succeeded" ($r.Code -eq 0)
    if ($r.Code -ne 0) { Write-Host $r.Text }
    Check "JVM started" (WaitFor { LastJavaPid } 15)
    $m = @(Marker)
    Check "app args arrived" (@($m -match "args alpha beta gamma").Count -gt 0)
    Check "jvm opt arrived" (@($m -match "prop hello world").Count -gt 0)
    $st = Pyjacket @("status", $ServiceName)
    Check "status shows running with a pid" (($st.Text -match "running") -and ($st.Text -match "pid:\s+\d+"))
    # Startup output is logged; once the window is over, console output isn't.
    Check "startup window marker written" (WaitFor { @(@(OutLines) -match "startup window \(20s\) over").Count -gt 0 } 60)
    # The app ticks every second, so this many seconds of ticks are produced
    # while output is suppressed.
    Start-Sleep 4
    $r = Pyjacket @("stop", $ServiceName)
    Check "stop succeeded" ($r.Code -eq 0)
    $m = @(Marker)
    Check "shutdown hook started" (@($m -match "hook started").Count -gt 0)
    Check "shutdown hook finished" (@($m -match "hook finished").Count -gt 0)
    Check "hook.txt written in $WorkDir (working dir)" (Test-Path (Join-Path $WorkDir "hook.txt"))
    Check "service stopped" ((Get-Service $ServiceName).Status -eq "Stopped")
    $lines = @(LastRunLines)
    $delay = StartDelay
    if (($null -ne $delay) -and ($delay -lt 18)) {
        Check "startup output in $ServiceName.out.log (tick 1)" (@($lines -match "^tick 1$").Count -gt 0)
        Check "startup output in $ServiceName.out.log (running in ...)" (@($lines -match "^running in").Count -gt 0)
    }
    else {
        Write-Host "SKIP  startup output checks: JVM took too long to start (delay $delay s, window 20s)" -ForegroundColor Yellow
    }
    $stopIdx = IndexOfLine $lines "pyjacket: stop requested"
    $winIdx = IndexOfLine $lines "startup window \(20s\) over"
    Check "window marker comes before the stop marker" (($winIdx -ge 0) -and ($stopIdx -gt $winIdx))
    $suppressed = -1
    if (($winIdx -ge 0) -and ($stopIdx -gt $winIdx)) {
        $suppressed = 0
        if ($stopIdx - $winIdx -gt 1) {
            $suppressed = @(@($lines[($winIdx + 1)..($stopIdx - 1)]) -match "^tick \d+$").Count
        }
    }
    Check "no console ticks between window marker and stop marker" ($suppressed -eq 0)
    $finIdx = LastIndexOfLine $lines "^hook finished$"
    Check "stop marker written" ($stopIdx -ge 0)
    Check "hook finished on console after the stop marker" (($finIdx -gt $stopIdx) -and ($stopIdx -ge 0))
    Check "exit marker written" (@($lines -match "pyjacket: JVM exited, exit code").Count -gt 0)
    Check "no unexpected-exit marker for a requested stop" (@($lines -match "exited unexpectedly").Count -eq 0)
    $events = @(Get-WinEvent -FilterHashtable @{ LogName = "Application"; ProviderName = $ServiceName } -ErrorAction SilentlyContinue)
    Check "wrapper wrote to the event log" ($events.Count -gt 0)
    Check "event log has the version/license banner" (@($events | Where-Object { $_.Message -match "pyjacket \d+\.\d+\.\d+.* \(Apache-2\.0, https://github\.com/fiscma/pyjacket/blob/v" }).Count -gt 0)
    $outAll = @(OutLines)
    $bannerIdx = IndexOfLine $outAll "pyjacket: pyjacket \d+\.\d+\.\d+.* \(Apache-2\.0, " 0
    $startIdx = IndexOfLine $outAll "pyjacket: JVM starting" 0
    Check "out.log has the banner marker before JVM starting" (($bannerIdx -ge 0) -and ($startIdx -gt $bannerIdx))

    # --- 2. restart ------------------------------------------------------
    Write-Host "`n2. restart"
    Remove-Item (Join-Path $WorkDir "hook.txt") -ErrorAction SilentlyContinue
    Pyjacket @("start", $ServiceName) | Out-Null
    Check "JVM started" (WaitFor { LastJavaPid } 15)
    $first = LastJavaPid
    $r = Pyjacket @("restart", $ServiceName)
    Check "restart succeeded" ($r.Code -eq 0)
    Check "restart started a new JVM" (WaitFor { $p = LastJavaPid; $p -and $p -ne $first } 15)
    $starts = @(@(Get-Content $outLog) -match "pyjacket: JVM starting")
    Check "output log keeps earlier starts (marker per start)" ($starts.Count -ge 2)

    # --- 3. crash -> SCM restart -----------------------------------------
    Write-Host "`n3. crash propagation"
    $first = LastJavaPid
    # Let this run's startup window end, then give it a few seconds of
    # suppressed ticks, so the crash dump has to come from the buffer.
    Check "startup window ended in this run" (WaitFor { @(@(LastRunLines) -match "startup window \(20s\) over").Count -gt 0 } 60)
    Start-Sleep 3
    New-Item (Join-Path $WorkDir "crash") | Out-Null
    Check "JVM crashed" (WaitFor { @(@(Marker) -match "crashing").Count -gt 0 } 10)
    Check "unexpected exit marker written" (WaitFor { @(@(OutLines) -match "exited unexpectedly, last").Count -gt 0 } 20)
    # Analyse the crashed run before SCM's restart (10s) appends a new one.
    $lines = @(OutLines)
    $u = LastIndexOfLine $lines "exited unexpectedly, last"
    $winIdx = -1
    if ($u -gt 0) {
        $r0 = LastIndexOfLine @($lines[0..($u - 1)]) "pyjacket: JVM starting"
        if ($r0 -ge 0) { $winIdx = IndexOfLine $lines "startup window \(20s\) over" $r0 }
    }
    if (($u -gt 0) -and ($winIdx -gt 0) -and ($winIdx -lt $u)) {
        $before = @(TickNumbers @($lines[$r0..($winIdx - 1)]))
        $dumped = @()
        for ($i = $u + 1; $i -lt $lines.Count; $i++) {
            if ($lines[$i] -match "^tick (\d+)$") { $dumped += [int]$Matches[1] } else { break }
        }
        Check "unexpected exit dumps recent console output (ticks)" ($dumped.Count -gt 0)
        Check "dumped ticks are contiguous" (IsContiguous $dumped)
        if ($before.Count -gt 0 -and $dumped.Count -gt 0) {
            $lastLogged = $before[$before.Count - 1]
            Check "dump continues where startup output ended (tick $($lastLogged + 1)), so it holds suppressed output" ($dumped[0] -eq $lastLogged + 1)
        }
        else {
            Write-Host "SKIP  dump continuity: no startup ticks were logged (slow JVM start)" -ForegroundColor Yellow
        }
        Check "exit marker has the crash exit code" ((IndexOfLine $lines "pyjacket: JVM exited, exit code 3" ($u + 1)) -gt 0)
    }
    else {
        Check "crashed run found in the log (start, window and unexpected-exit markers)" $false
    }
    Check "SCM restarted the service (new JVM pid)" (WaitFor { $p = LastJavaPid; $p -and $p -ne $first } 30)
    $since = (Get-Date).AddMinutes(-3)
    $events = @(Get-WinEvent -FilterHashtable @{ LogName = "System"; ProviderName = "Service Control Manager"; StartTime = $since } -ErrorAction SilentlyContinue |
        Where-Object { $_.Message -like "*$ServiceName*" -and $_.Id -in 7024, 7031, 7034 })
    Check "SCM logged a failure event (7024/7031/7034)" ($events.Count -gt 0)

    # --- 4. wrapper killed -> no orphan ----------------------------------
    Write-Host "`n4. no orphaned JVM"
    [void](WaitFor { $s = Get-CimInstance Win32_Service -Filter "Name='$ServiceName'"; $s.State -eq "Running" -and $s.ProcessId -gt 0 } 30)
    $javaPid = LastJavaPid
    $wrapperPid = (Get-CimInstance Win32_Service -Filter "Name='$ServiceName'").ProcessId
    Check "wrapper running with a pid" ($wrapperPid -gt 0)
    if ($wrapperPid -gt 0) { Stop-Process -Id $wrapperPid -Force }
    Check "java.exe $javaPid gone after wrapper was killed" (WaitFor { -not (Get-Process -Id $javaPid -ErrorAction SilentlyContinue) } 10)
    # Recovery restarts the service 10s later. Wait for that so uninstall
    # doesn't race it.
    [void](WaitFor { $p = LastJavaPid; $p -and $p -ne $javaPid -and (Get-Service $ServiceName).Status -eq "Running" } 30)

    # --- 4b. started pattern ---------------------------------------------
    # Reinstall with a pattern that matches the app's third tick line. Output
    # up to and including that line is logged, the marker follows, later
    # ticks are suppressed long before the 60s window ends.
    Write-Host "`n4b. started pattern"
    $r = Pyjacket @("uninstall", $ServiceName)
    Check "uninstall before reinstall succeeded" ($r.Code -eq 0)
    Check "service removed before reinstall" (WaitFor { -not (ServiceExists) } 10)
    Remove-Item "$outLog*" -ErrorAction SilentlyContinue
    $r = Pyjacket @("install", "--name", $ServiceName, "--jar", (Join-Path $WorkDir "hook.jar"),
        "--java", $JavaPath, "--stop-timeout", "30s", "--startup-window", "60s", "--start", "manual",
        "--started-pattern", '^tick 3$')
    Check "install with --started-pattern succeeded" ($r.Code -eq 0)
    if ($r.Code -ne 0) { Write-Host $r.Text }
    $st = Pyjacket @("status", $ServiceName)
    Check "status shows the started pattern" ($st.Text.Contains('^tick 3$'))
    $bad = Pyjacket @("install", "--name", $BadName, "--jar", (Join-Path $WorkDir "hook.jar"),
        "--java", $JavaPath, "--started-pattern", "(unclosed")
    Check "install refuses an invalid pattern, naming started-pattern" (($bad.Code -ne 0) -and ($bad.Text -match "started-pattern") -and -not (Get-Service $BadName -ErrorAction SilentlyContinue))
    Check "refused install left no event source" (-not (Test-Path $badSourceKey))
    $r = Pyjacket @("start", $ServiceName)
    Check "start succeeded" ($r.Code -eq 0)
    Check "started marker written" (WaitFor { @(@(OutLines) -match "application started after .* \(matched started-pattern\)").Count -gt 0 } 60)
    Start-Sleep 4
    $r = Pyjacket @("stop", $ServiceName)
    Check "stop succeeded" ($r.Code -eq 0)
    $lines = @(LastRunLines)
    $startedIdx = IndexOfLine $lines "application started after"
    $stopIdx = IndexOfLine $lines "pyjacket: stop requested"
    Check "matching line is logged before the started marker" (($startedIdx -gt 0) -and ($lines[$startedIdx - 1] -match "^tick 3$"))
    Check "window marker is absent (the pattern ended startup)" (@($lines -match "startup window .* over").Count -eq 0)
    $later = 0
    if (($startedIdx -ge 0) -and ($stopIdx -gt $startedIdx + 1)) {
        $later = @(@($lines[($startedIdx + 1)..($stopIdx - 1)]) -match "^tick \d+$").Count
    }
    Check "stop marker written" ($stopIdx -gt 0)
    Check "no console ticks between started marker and stop marker" (($startedIdx -ge 0) -and ($stopIdx -gt $startedIdx) -and ($later -eq 0))
    # Only "no events found" may be swallowed; any other query error fails the check.
    $queryOk = $true
    $warnEvents = @()
    try {
        $warnEvents = @(Get-WinEvent -FilterHashtable @{ LogName = "Application"; ProviderName = $ServiceName } -ErrorAction Stop |
            Where-Object { $_.Message -like "*start pattern not seen*" })
    }
    catch {
        if ($_.FullyQualifiedErrorId -notmatch "NoMatchingEventsFound") { $queryOk = $false; Write-Host "event log query failed: $_" }
    }
    Check "no start pattern warning in the event log" ($queryOk -and ($warnEvents.Count -eq 0))

    # --- 5. uninstall ----------------------------------------------------
    Write-Host "`n5. uninstall"
    $r = Pyjacket @("uninstall", $ServiceName)
    Check "uninstall succeeded" ($r.Code -eq 0)
    if ($r.Code -ne 0) { Write-Host $r.Text }
    Check "service removed" (WaitFor { -not (ServiceExists) } 10)
    Check "event source removed" (-not (Test-Path $sourceKey))
    $st = Pyjacket @("status", $ServiceName)
    Check "status reports not installed" ($st.Code -ne 0)
}
finally {
    if ($failed) {
        Write-Host "`n--- event log ($ServiceName) ---"
        Get-WinEvent -FilterHashtable @{ LogName = "Application"; ProviderName = $ServiceName } -MaxEvents 20 -ErrorAction SilentlyContinue |
            ForEach-Object { "$($_.TimeCreated) $($_.LevelDisplayName): $($_.Message)" }
        Write-Host "--- Service Control Manager ---"
        Get-WinEvent -FilterHashtable @{ LogName = "System"; ProviderName = "Service Control Manager"; StartTime = $testStart } -MaxEvents 20 -ErrorAction SilentlyContinue |
            ForEach-Object { "$($_.TimeCreated) $($_.Id): $($_.Message)" }
        Write-Host "--- out.log ---"
        Get-Content $outLog -Tail 40 -ErrorAction SilentlyContinue
    }
    Cleanup
    Write-Host "`nLogs: $outLog, $(Join-Path $WorkDir 'hook.txt')"
}

if ($failed) { Write-Host "`n$failed check(s) failed" -ForegroundColor Red; exit 1 }
Write-Host "`nall checks passed" -ForegroundColor Green
