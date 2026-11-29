param([switch]$CleanupOnly)

$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

function Stop-OldToolServer {
    # Get-NetTCPConnection can report PID 0 for this app on some Windows
    # builds. A real bind attempt is the reliable test for a free port.
    function Test-ToolPortAvailable {
        $listener = [System.Net.Sockets.TcpListener]::new([System.Net.IPAddress]::Loopback, 5050)
        try {
            $listener.Start()
            return $true
        } catch [System.Net.Sockets.SocketException] {
            return $false
        } finally {
            $listener.Stop()
        }
    }

    $workspace = [System.IO.Path]::GetFullPath($PSScriptRoot).TrimEnd('\')
    for ($round = 0; $round -lt 20; $round++) {
        if (Test-ToolPortAvailable) { return }
        try {
            $state = Invoke-RestMethod "http://127.0.0.1:5050/api/state" -TimeoutSec 2
            if ($null -eq $state.accounts -or $null -eq $state.jobs -or $null -eq $state.logs) { throw "API mismatch" }
        } catch {
            throw "Port 5050 is occupied by another application. Stop it before running TOOL V1 RING."
        }
        if ($state.scheduler.running) {
            throw "Tool is creating images. Stop the job before restarting it."
        }

        $toolProcess = $null
        try {
            $identity = Invoke-RestMethod "http://127.0.0.1:5050/api/system/identity" -TimeoutSec 2
            $reportedWorkspace = [System.IO.Path]::GetFullPath([string]$identity.workspace).TrimEnd('\')
            if (-not [string]::Equals($workspace, $reportedWorkspace, [System.StringComparison]::OrdinalIgnoreCase)) {
                throw "The server belongs to a different workspace."
            }
            $toolProcess = Get-CimInstance Win32_Process -Filter "ProcessId = $($identity.pid)"
        } catch {
            if ($_.Exception.Message -like "*different workspace*") { throw }
            # One-time migration for a server started before the identity
            # endpoint was added. Only accept one relative app.py process.
            $legacy = @(Get-CimInstance Win32_Process -Filter "Name = 'python.exe'" |
                Where-Object { $_.CommandLine -match '(?i)(?:^|\s)"?app\.py"?\s*$' })
            if ($legacy.Count -ne 1) {
                throw "Port 5050 belongs to an unrecognized process; it was not stopped."
            }
            $toolProcess = $legacy[0]
        }
        if ($null -eq $toolProcess -or $toolProcess.Name -ne "python.exe" -or
            $toolProcess.CommandLine -notmatch '(?i)(app|runner)\.py') {
            throw "Port 5050 belongs to an unrecognized process; it was not stopped."
        }

        try {
            $null = Invoke-RestMethod "http://127.0.0.1:5050/api/system/shutdown" -Method Post -ContentType "application/json" -Body "{}" -TimeoutSec 45
        } catch {
            Write-Warning "The old server did not complete browser cleanup: $($_.Exception.Message)"
        }
        $runningProcess = Get-Process -Id ([int]$toolProcess.ProcessId) -ErrorAction SilentlyContinue
        if ($runningProcess) {
            try { $runningProcess.Kill() }
            catch [System.InvalidOperationException] {
                if (-not $runningProcess.HasExited) { throw }
            }
        }
        Start-Sleep -Milliseconds 400
    }
    throw "Could not obtain exclusive use of port 5050. Stop other Cursor Run sessions."
}

Stop-OldToolServer
if ($CleanupOnly) { exit 0 }
& python runner.py --skip-cleanup
exit $LASTEXITCODE
