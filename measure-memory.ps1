param(
    [string] $Executable = (Join-Path $PSScriptRoot 'build/lock_free_demo.exe'),
    [ValidateRange(1, [int]::MaxValue)]
    [int] $Seconds = 300,
    [ValidateRange(1, [int]::MaxValue)]
    [int] $IntervalMs = 100,
    [string] $OutputDirectory = (Join-Path $PSScriptRoot "build/memory-$([DateTime]::UtcNow.ToString('yyyyMMdd-HHmmss-fff'))-$PID")
)

$ErrorActionPreference = 'Stop'
$startInfo = [Diagnostics.ProcessStartInfo]::new((Resolve-Path -LiteralPath $Executable).Path)
$startInfo.Arguments = "--seconds $Seconds"
$startInfo.UseShellExecute = $false
$startInfo.CreateNoWindow = $true
$startInfo.RedirectStandardOutput = $true
$startInfo.RedirectStandardError = $true

$outputPath = (New-Item -Path $OutputDirectory -ItemType Directory).FullName
$samples = [Collections.Generic.List[object]]::new()
$clock = [Diagnostics.Stopwatch]::StartNew()
$launchUtcMs = [DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds()
Write-Output "Running one test for $Seconds seconds ($IntervalMs ms requested sample interval)."
Write-Output "Results directory: $outputPath"

$process = [Diagnostics.Process]::Start($startInfo)
try {
    $stdoutTask = $process.StandardOutput.ReadToEndAsync()
    $stderrTask = $process.StandardError.ReadToEndAsync()
    while (-not $process.HasExited) {
        $process.Refresh()
        try {
            $workingSet = $process.WorkingSet64
            $privateBytes = $process.PrivateMemorySize64
        }
        catch {
            if (-not $process.HasExited) { throw }
            break
        }
        if ($workingSet -gt 0 -and $privateBytes -gt 0) {
            $samples.Add([pscustomobject]@{
                utc_ms = $launchUtcMs + $clock.ElapsedMilliseconds
                working_set_bytes = $workingSet
                private_bytes = $privateBytes
            })
        }
        Start-Sleep -Milliseconds $IntervalMs
    }

    $process.WaitForExit()
    $exitCode = $process.ExitCode
    $stdout = $stdoutTask.GetAwaiter().GetResult()
    $stderr = $stderrTask.GetAwaiter().GetResult()
}
finally {
    try {
        if (-not $process.HasExited) {
            try { $process.Kill() }
            catch { if (-not $process.HasExited) { throw } }
            $process.WaitForExit()
        }
    }
    finally {
        $process.Dispose()
    }
}

$stdout | Set-Content -LiteralPath (Join-Path $outputPath 'stdout.log') -Encoding utf8 -NoNewline
$stderr | Set-Content -LiteralPath (Join-Path $outputPath 'stderr.log') -Encoding utf8 -NoNewline
$loadStart = [regex]::Match($stdout, '(?m)^start_utc_ms,(\d+)\r?$')
$loadTime = [regex]::Match($stdout, '(?m)^load_elapsed_ms,(\d+)\r?$')
$peak = [regex]::Match($stdout, '(?m)^peak_working_set_bytes,(\d+)\r?$')
$hasLoadWindow = $loadStart.Success -and $loadTime.Success
$startUtcMs = $launchUtcMs
$elapsedMs = 0L
if ($hasLoadWindow) {
    $startUtcMs = [long] $loadStart.Groups[1].Value
    $elapsedMs = [long] $loadTime.Groups[1].Value
}

$rows = foreach ($sample in $samples) {
    $elapsed = $sample.utc_ms - $startUtcMs
    $phase = 'unknown'
    if ($hasLoadWindow) {
        $phase = if ($elapsed -lt 0) { 'startup' } elseif ($elapsed -le $elapsedMs) { 'load' } else { 'shutdown' }
    }
    [pscustomobject]@{
        elapsed_ms = $elapsed
        phase = $phase
        working_set_bytes = $sample.working_set_bytes
        private_bytes = $sample.private_bytes
    }
}
$rows | Export-Csv -LiteralPath (Join-Path $outputPath 'memory.csv') -Encoding utf8 -NoTypeInformation

$stackCsv = foreach ($line in ($stdout -split '\r?\n')) {
    if ($line.StartsWith('sample_header,') -or $line.StartsWith('sample,')) {
        $line.Substring($line.IndexOf(',') + 1)
    }
    elseif ($line -and $line -notmatch '^(start_utc_ms|load_elapsed_ms|peak_working_set_bytes),') {
        Write-Host $line
    }
}
$stackCsv | Set-Content -LiteralPath (Join-Path $outputPath 'stack.csv') -Encoding utf8

if ($exitCode -ne 0) {
    throw "Stress test failed (exit code $exitCode). $stderr"
}
if (-not $hasLoadWindow -or $elapsedMs -lt ([long] $Seconds * 1000) -or
    -not $peak.Success -or [long] $peak.Groups[1].Value -le 0) {
    throw 'Stress test did not report a complete load window and process peak.'
}
$loadSamples = @($rows | Where-Object { $_.phase -eq 'load' })
if ($loadSamples.Count -eq 0) {
    throw 'No memory samples were collected during the load window.'
}

$summary = [pscustomobject]@{
    executable = $startInfo.FileName
    arguments = $startInfo.Arguments
    requested_sample_interval_ms = $IntervalMs
    load_elapsed_ms = $elapsedMs
    load_samples = $loadSamples.Count
    peak_working_set_bytes = [long] $peak.Groups[1].Value
    max_sampled_working_set_bytes = [long] (($loadSamples | Measure-Object -Property working_set_bytes -Maximum).Maximum)
    max_sampled_private_bytes = [long] (($loadSamples | Measure-Object -Property private_bytes -Maximum).Maximum)
}
$summary | ConvertTo-Json | Set-Content -LiteralPath (Join-Path $outputPath 'summary.json') -Encoding utf8
$summary | Format-List
