#Requires -Version 7.0
<#
.SYNOPSIS
Checks configured HTTP endpoints concurrently and reports availability transitions.
.PARAMETER Once
Runs one cycle using fresh session state.
.PARAMETER TestWebhook
Sends a sample site_down event for example.invalid and exits.
.EXAMPLE
pwsh -NoProfile -File ./Uptime-Monitor.ps1 -Once
#>
[CmdletBinding(DefaultParameterSetName='Monitor')]
param(
    [Parameter(ParameterSetName='Monitor')][switch]$Once,
    [Parameter(ParameterSetName='Test')][switch]$TestWebhook
)
$ErrorActionPreference = 'Stop'
$versionTag = 'uptime-monitor/1.0'
$config = @{
    SITES = @('https://www.google.com','https://www.github.com','https://www.cloudflare.com')
    CHECK_INTERVAL_SECONDS = 300
    FAILURE_THRESHOLD = 2
}
$logPath = Join-Path $PWD 'uptime_monitor.log'

function Assert-HttpUrl($Value, $Key) {
    $uri = $null
    if ($Value -isnot [string] -or $Value -match '[\s\\#\x00-\x1f\x7f]' -or
        $Value -notmatch '^https?://' -or
        ![uri]::TryCreate($Value, [UriKind]::Absolute, [ref]$uri) -or
        !$uri.Host -or $uri.Port -eq 0 -or $uri.UserInfo) {
        throw "$Key requires an absolute HTTP(S) URL without credentials or fragment"
    }
}

function Write-Log($Level, $Message) {
    $line = "{0:yyyy-MM-dd HH:mm:ss} | {1,-7} | {2}{3}" -f [datetime]::UtcNow,$Level,$Message,[Environment]::NewLine
    $file = [IO.FileInfo]::new($logPath)
    if ($file.Exists -and $file.Length + [Text.Encoding]::UTF8.GetByteCount($line) -ge 1MB) {
        for ($i = 3; $i -ge 1; $i--) {
            $source = if ($i -eq 1) { $logPath } else { "$logPath.$($i-1)" }
            if ([IO.File]::Exists($source)) { [IO.File]::Move($source, "$logPath.$i", $true) }
        }
    }
    [IO.File]::AppendAllText($logPath, $line)
}

function Format-Utc([long]$Epoch) {
    [DateTimeOffset]::FromUnixTimeSeconds($Epoch).UtcDateTime.ToString('yyyy-MM-ddTHH:mm:ssZ')
}

function Format-Color($Text, $Rgb) {
    if ($useColor) { return "$([char]27)[38;2;$($Rgb)m$Text$([char]27)[0m" }
    return $Text
}

function Send-Alert($Payload) {
    $body = $Payload | ConvertTo-Json -Compress
    if (!$hook) {
        Write-Log INFO "alert | $body"
        return $true
    }
    for ($attempt = 1; $attempt -le 4 -and !$stopper.Stop.IsSet; $attempt++) {
        $request = [Net.Http.HttpRequestMessage]::new([Net.Http.HttpMethod]::Post, $hook)
        $request.Content = [Net.Http.StringContent]::new($body, [Text.Encoding]::UTF8, 'application/json')
        $response = $null
        try {
            $response = $client.SendAsync($request, 'ResponseHeadersRead').GetAwaiter().GetResult()
            if ($response.IsSuccessStatusCode) { return $true }
            $reason = "HTTP $([int]$response.StatusCode)"
        } catch {
            $reason = 'Transport error'
        } finally {
            if ($response) { $response.Dispose() }
            $request.Dispose()
        }
        Write-Log ERROR "webhook | $($Payload.event) | attempt $attempt/4 | $reason"
        if ($attempt -lt 4) { [void]$stopper.Stop.Wait(1000 * [math]::Pow(2, $attempt-1)) }
    }
    return $false
}

function Update-Site($State, $Result, $SharedFailure) {
    $State.Total++
    $eventData = @{site=$State.Name; url=$Result.Url; status_code=$Result.Code; monitor=$versionTag}
    if ($Result.Error) {
        if ($SharedFailure) { $State.Failures = 0; return }
        $State.Failures++
        if (!$State.Down -and $State.Failures -ge $config.FAILURE_THRESHOLD) {
            $State.Down = $true
            $State.Changed = $Result.At
            return $eventData + @{event='site_down'; consecutive_failures=$State.Failures
                error=$Result.Error; detected_at=(Format-Utc $Result.At)}
        }
    } else {
        $State.Good++
        $State.Failures = 0
        if ($State.Down) {
            $elapsed = [math]::Max([long]0, [long]($Result.At - $State.Changed))
            $State.Down = $false
            $State.Changed = $Result.At
            return $eventData + @{event='site_up'; response_ms=$Result.Ms
                downtime_seconds=$elapsed; recovered_at=(Format-Utc $Result.At)}
        }
    }
}

if (Test-Path -LiteralPath ./config.json) {
    $fileConfig = Get-Content -Raw -LiteralPath ./config.json | ConvertFrom-Json -AsHashtable
    if ($fileConfig -isnot [Collections.IDictionary]) { throw 'config.json requires a JSON object' }
    foreach ($key in $fileConfig.Keys) {
        if ($key -cnotin $config.Keys) { throw 'Unsupported configuration key in config.json' }
        $config[$key] = $fileConfig[$key]
    }
}
foreach ($key in @($config.Keys)) {
    $value = [Environment]::GetEnvironmentVariable($key)
    if ($null -ne $value) {
        if ($key -eq 'SITES') { $config[$key] = $value.Split(',') }
        else { $config[$key] = $value }
    }
}
foreach ($key in 'CHECK_INTERVAL_SECONDS','FAILURE_THRESHOLD') {
    $number = 0
    if ([string]$config[$key] -cnotmatch '^[1-9][0-9]{0,9}$' -or
        ![int]::TryParse([string]$config[$key], [ref]$number)) { throw "$key requires a positive 32-bit integer" }
    $config[$key] = $number
}
$hook = $env:WEBHOOK_URL
if ($null -eq $hook -and (Test-Path -LiteralPath .env -PathType Leaf)) {
    foreach ($line in (Get-Content -LiteralPath .env -Encoding utf8)) {
        if ($line -cmatch '^\s*WEBHOOK_URL\s*=(.*)$') {
            $hook = $Matches[1].Trim()
            break
        }
    }
}
if ($hook) { Assert-HttpUrl $hook WEBHOOK_URL }
if ($TestWebhook -and !$hook) { throw '-TestWebhook requires WEBHOOK_URL' }
if ($config.SITES -isnot [array] -or !$config.SITES.Count) { throw 'SITES requires a nonempty URL array' }
$states = [Collections.Specialized.OrderedDictionary]::new([StringComparer]::Ordinal)
foreach ($entry in $config.SITES) {
    if ($entry -isnot [string]) { throw 'SITES requires URLs' }
    $url = $entry.Trim()
    Assert-HttpUrl $url SITES
    if ($states.Contains($url)) { throw 'SITES contains duplicate URLs' }
    $name = ([uri]$url).Host -replace '^www\.',''
    $states.Add($url, @{Name=$name; Label=$name; Total=0L; Good=0L; Failures=0L; Down=$false; Changed=$null})
}
$width = 4
foreach ($url in $states.Keys) {
    $state = $states[$url]
    if (@($states.Values | Where-Object Name -eq $state.Name).Count -gt 1) { $state.Label = $url }
    $width = [math]::Max($width, $state.Label.Length)
}

# Runtime callbacks can run on threads without a PowerShell runspace.
if (!('UptimeStop' -as [type])) {
    Add-Type -TypeDefinition @'
using System;
using System.Threading;
public sealed class UptimeStop : IDisposable {
    public readonly ManualResetEventSlim Stop = new ManualResetEventSlim();
    private readonly ManualResetEventSlim finished = new ManualResetEventSlim();
    public UptimeStop() { AppDomain.CurrentDomain.ProcessExit += OnExit; }
    private void OnExit(object sender, EventArgs e) {
        Stop.Set();
        finished.Wait(TimeSpan.FromSeconds(25));
    }
    public void Dispose() {
        AppDomain.CurrentDomain.ProcessExit -= OnExit;
        finished.Set();
    }
}
'@
}
$stopper = [UptimeStop]::new()
$termRegistration = $null
if (!$IsWindows -and ('System.Runtime.InteropServices.PosixSignalRegistration' -as [type])) {
    if (!('UptimeTerm' -as [type])) {
        Add-Type -TypeDefinition @'
using System;
using System.Threading;
using System.Runtime.InteropServices;
public static class UptimeTerm {
    public static IDisposable Listen(ManualResetEventSlim stop) {
        return PosixSignalRegistration.Create(PosixSignal.SIGTERM, context => {
            context.Cancel = true;
            stop.Set();
        });
    }
}
'@
    }
    $termRegistration = [UptimeTerm]::Listen($stopper.Stop)
}
$handler = [Net.Http.HttpClientHandler]::new()
$handler.AllowAutoRedirect = $false
$client = [Net.Http.HttpClient]::new($handler)
$client.Timeout = [timespan]::FromSeconds(10)
$client.DefaultRequestHeaders.UserAgent.ParseAdd($versionTag)
$useColor = $Host.UI.SupportsVirtualTerminal -and ![Console]::IsOutputRedirected -and
    $null -eq [Environment]::GetEnvironmentVariable('NO_COLOR')
$slate = '134;148;164'
$cycles = 0
Write-Log INFO 'monitor | Started'
try {
    $banner = @('Website Uptime Monitor  /  1.0', "Interval  $($config.CHECK_INTERVAL_SECONDS) s",
                $(if ($hook) { "Alerts    $(([uri]$hook).Host)/***" } else { 'Alerts    Local log' }))
    $n = ($banner | Measure-Object -Property Length -Maximum).Maximum
    Format-Color ('┌' + '─' * ($n+2) + '┐') $slate
    foreach ($line in $banner) { Format-Color ("│ " + $line.PadRight($n) + " │") $slate }
    Format-Color ('└' + '─' * ($n+2) + '┘') $slate
    if ($TestWebhook) {
        $sample = @{event='site_down'; site='example.invalid'; url='https://example.invalid'
            consecutive_failures=$config.FAILURE_THRESHOLD; status_code=503; error='HTTP 503'
            detected_at=(Format-Utc ([DateTimeOffset]::UtcNow.ToUnixTimeSeconds())); monitor=$versionTag}
        if (Send-Alert $sample) { 'Sample delivered.'; exit 0 }
        'Sample delivery failed.'
        exit 1
    }
    while (!$stopper.Stop.IsSet) {
        $cycle = [Diagnostics.Stopwatch]::StartNew()
        $results = $states.Keys | ForEach-Object -ThrottleLimit $states.Count -Parallel {
            $http = $using:client
            $timer = [Diagnostics.Stopwatch]::StartNew()
            $url = $_
            $code = $null
            $errorText = ''
            $response = $null
            try {
                $response = $http.GetAsync($url, 'ResponseHeadersRead').GetAwaiter().GetResult()
                $code = [int]$response.StatusCode
                if ($code -ge 400) { $errorText = "HTTP $code" }
            } catch {
                $errorText = $_.Exception.GetBaseException().Message -replace '[\r\n]+',' '
            } finally {
                if ($response) { $response.Dispose() }
            }
            [pscustomobject]@{Url=$url; Code=$code; Ms=$timer.ElapsedMilliseconds
                Error=$errorText; At=[DateTimeOffset]::UtcNow.ToUnixTimeSeconds()}
        }
        $byUrl = [Collections.Generic.Dictionary[string,object]]::new([StringComparer]::Ordinal)
        foreach ($r in $results) { $byUrl.Add($r.Url, $r) }
        $shared = $states.Count -gt 1 -and !@($results | Where-Object { !$_.Error }).Count
        if ($shared) { Write-Log WARNING 'monitor | Possible local network issue | All probes failed' }
        $alerts = @()
        Format-Color ('─' * ($width + 60)) $slate
        'Site'.PadRight($width) + '  Status  Code  Latency    Uptime %  Last Change (UTC)'
        foreach ($url in $states.Keys) {
            $state = $states[$url]
            $r = $byUrl[$url]
            $alert = Update-Site $state $r $shared
            $note = $r.Error
            if ($alert) {
                $alerts += $alert
                if ($state.Down) { $note += ' | Service degraded' }
                else {
                    $sec = $alert.downtime_seconds
                    $note = "Service restored after $([math]::Floor($sec/60))m $($sec%60)s"
                }
            }
            if ($state.Down) { $status='DOWN'; $level='ERROR'; $rgb='180;81;86' }
            elseif ($r.Error) { $status='WARN'; $level='WARNING'; $rgb='202;161;93' }
            else { $status='UP'; $level='INFO'; $rgb='117;177;146' }
            $code = $r.Code ?? '-'
            if ($note) { $note = " | $note" }
            Write-Log $level ("{0} | {1,-4} | {2} | {3} ms{4}" -f $state.Label,$status,$code,$r.Ms,$note)
            $changed = if ($null -ne $state.Changed) { Format-Utc $state.Changed } else { '-' }
            $tinted = Format-Color $status.PadRight(6) $rgb
            '{0}  {1}  {2,-4}  {3,-9}  {4,7:F2}%  {5}' -f $state.Label.PadRight($width),
                $tinted,$code,"$($r.Ms) ms",(100.0*$state.Good/$state.Total),$changed
        }
        $cycles++
        foreach ($alert in $alerts) { [void](Send-Alert $alert) }
        if ($Once) { break }
        while (!$stopper.Stop.IsSet -and $cycle.Elapsed.TotalSeconds -lt $config.CHECK_INTERVAL_SECONDS) {
            Start-Sleep -Milliseconds 100
        }
    }
} finally {
    try {
        $checks = ($states.Values | ForEach-Object { $_.Total } | Measure-Object -Sum).Sum
        $summary = "Stopped | $cycles cycles | $checks checks"
        Write-Log INFO "monitor | $summary"
        [Console]::WriteLine($summary)
    } finally {
        if ($termRegistration) { $termRegistration.Dispose() }
        $client.Dispose()
        $stopper.Dispose()
    }
}
