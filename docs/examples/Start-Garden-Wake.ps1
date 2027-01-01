param([Parameter(Mandatory)][ValidatePattern('^[a-zA-Z0-9_-]+$')][string]$Role, [switch]$Remember)
$ErrorActionPreference = 'Stop'
$repo = (Resolve-Path "$PSScriptRoot\..\..").Path
$bridge = Join-Path ([Environment]::GetFolderPath('LocalApplicationData')) 'VEIL\GardenWakeBridge\v0.2.1'
$cache = Join-Path $bridge "$Role.token.dpapi"
$endpoint = Join-Path $repo 'data\web_service.json'
$inject = Join-Path $repo 'docs\examples\garden_wake_inject.py'
$python = Join-Path $repo '.venv\Scripts\python.exe'
$roleConfig = Join-Path $repo "characters\$Role\character.toml"
$created = $false
$mutex = [Threading.Mutex]::new($true, "Local\VEIL-GardenWake-$Role", [ref]$created)
if (!$created) { $mutex.Dispose(); throw 'Garden wake is already running.' }
try {
    foreach ($path in @($inject, $python, "$bridge\dist\cli.js")) {
        if (!(Test-Path -LiteralPath $path -PathType Leaf)) { throw "Missing $path" }
    }
    if (!(Select-String -LiteralPath $roleConfig -Pattern '^\s*garden_wake_enabled\s*=\s*true\s*$' -Quiet)) {
        throw 'Garden wake is disabled.'
    }
    $state = Get-Content -LiteralPath $endpoint -Raw | ConvertFrom-Json
    if ($state.role_id -cne $Role) { throw 'Wrong VEIL role.' }
    $health = Invoke-RestMethod -Uri ('http://127.0.0.1:{0}/api/health' -f [int]$state.port) -Headers @{'X-Token'=$state.token} -TimeoutSec 5
    if (!$health.ready -or $health.stopping -or $health.stopped -or $health.role_id -cne $Role) { throw 'Selected role is not ready.' }
    $secret = if (!$Remember -and (Test-Path -LiteralPath $cache)) {
        Get-Content -LiteralPath $cache -Raw | ConvertTo-SecureString
    } else {
        Read-Host 'Garden machine token (hidden)' -AsSecureString
    }
    if (!$secret.Length) { throw 'Machine token is required.' }
    $proc = [Diagnostics.ProcessStartInfo]::new()
    $proc.UseShellExecute = $false
    $proc.FileName = (Get-Command node.exe -CommandType Application | Select-Object -First 1).Source
    $proc.Arguments = '"{0}\dist\cli.js" run' -f $bridge
    $proc.EnvironmentVariables['GARDEN_BASE_URL'] = 'https://wake-v1.abysslumina.com'
    $proc.EnvironmentVariables['GARDEN_INJECTOR_EXECUTABLE'] = $python
    $proc.EnvironmentVariables['GARDEN_INJECTOR_ARGS_JSON'] = ConvertTo-Json -Compress -InputObject @($inject,'--endpoint',$endpoint,'--role',$Role)
    $proc.EnvironmentVariables['GARDEN_INJECTOR_WORKING_DIRECTORY'] = $repo
    $proc.RedirectStandardError = $true
    while ($true) {
        $connected = $null
        $lost = $false
        $proc.EnvironmentVariables['GARDEN_MACHINE_TOKEN'] = [Net.NetworkCredential]::new('', $secret).Password
        $child = [Diagnostics.Process]::Start($proc)
        $proc.EnvironmentVariables.Remove('GARDEN_MACHINE_TOKEN')
        try {
            while ($null -ne ($line = $child.StandardError.ReadLine())) {
                [Console]::Error.WriteLine($line)
                if ($line -match ' INFO Garden SSE connected ') {
                    $connected = [Diagnostics.Stopwatch]::StartNew()
                    if ($Remember) {
                        [IO.File]::WriteAllText($cache, (ConvertFrom-SecureString -SecureString $secret))
                        $Remember = $false
                    }
                }
                $lost = $line -match ' ERROR bridge failed \{"error":"(SSE stream failed: terminated|Garden SSE stream ended; restart the bridge manually after checking Garden status)"\}$'
            }
            $child.WaitForExit()
            if ($child.ExitCode -eq 0) { break }
            if ($child.ExitCode -ne 2 -or !$lost -or !$connected -or $connected.Elapsed.TotalMinutes -lt 15) {
                throw 'Garden stopped. Check the bridge error above.'
            }
        } finally {
            if (!$child.HasExited) { $child.Kill() }
            $child.Dispose()
        }
        Write-Warning 'Established Garden stream lost. One recovery attempt in 60 seconds.'
        Start-Sleep -Seconds 60
    }
} finally {
    if ($secret) { $secret.Dispose() }
    $mutex.ReleaseMutex()
    $mutex.Dispose()
}
