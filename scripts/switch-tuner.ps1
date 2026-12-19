# Preview first, stop Jellyfin yourself, then repeat with -Apply.
# Multiple tuners require -CurrentUrl matching exactly one existing source URL.
# Example: .\switch-tuner.ps1 -CurrentUrl <existing-url> -Url http://localhost:8555/playlist.m3u
# Restart Jellyfin yourself after applying, then run Refresh Guide in the dashboard.
# Stream sharing defaults off for the proxy. Use -AllowStreamSharing for rollback.
# IgnoreDts and scheduled tasks are preserved.
[CmdletBinding()]
param(
    [Parameter(Mandatory)][string]$Url,
    [string]$CurrentUrl,
    [switch]$AllowStreamSharing,
    [switch]$Apply,
    [string]$ConfigPath = 'C:\ProgramData\Jellyfin\Server\config\livetv.xml'
)
$ErrorActionPreference = 'Stop'
$destination = $null
if (-not [Uri]::TryCreate($Url, [UriKind]::Absolute, [ref]$destination) -or
    $destination.Scheme -notin @('http', 'https') -or -not $destination.Host) {
    throw 'Destination must be an absolute HTTP or HTTPS URL.'
}
# Parser exceptions can contain credentials from the configuration.
try {
    $ConfigPath = (Get-Item -LiteralPath $ConfigPath).FullName
    $original = [IO.File]::ReadAllBytes($ConfigPath)
    $xml = New-Object System.Xml.XmlDocument
    $xml.PreserveWhitespace = $true
    $xml.XmlResolver = $null
    $settings = New-Object System.Xml.XmlReaderSettings
    $settings.DtdProcessing = [System.Xml.DtdProcessing]::Prohibit
    $stream = New-Object IO.MemoryStream(,$original)
    $reader = [System.Xml.XmlReader]::Create($stream, $settings)
    try { $xml.Load($reader) } finally { $reader.Dispose(); $stream.Dispose() }
} catch { throw 'Unable to read a valid Live TV XML configuration. No changes made.' }
$tuners = @($xml.SelectNodes('/LiveTvOptions/TunerHosts/TunerHostInfo') |
    Where-Object { $_.Type -eq 'm3u' })
if ($PSBoundParameters.ContainsKey('CurrentUrl')) {
    if ([string]::IsNullOrWhiteSpace($CurrentUrl)) { throw 'CurrentUrl cannot be empty.' }
    $tuners = @($tuners | Where-Object { [string]::Equals($_.Url, $CurrentUrl, [StringComparison]::Ordinal) })
}
if ($tuners.Count -ne 1) {
    throw "Selection matched $($tuners.Count) M3U tuners. Supply -CurrentUrl matching exactly one existing tuner. No changes made."
}
$tuner = $tuners[0]
if (-not $tuner.SelectSingleNode('Url')) { throw 'Selected tuner has no URL element.' }
$tuner.Url = $Url
$sharing = $tuner.SelectSingleNode('AllowStreamSharing')
if (-not $sharing) {
    $sharing = $xml.CreateElement('AllowStreamSharing')
    [void]$tuner.AppendChild($sharing)
}
$sharing.InnerText = ([bool]$AllowStreamSharing).ToString().ToLowerInvariant()
Write-Host "Selected one M3U tuner. AllowStreamSharing will be $($sharing.InnerText)."
if ($tuner.IgnoreDts -eq 'true') {
    Write-Warning 'Ignore DTS is enabled. Turn it off in the dashboard when using the proxy.'
}
Write-Host 'Changing the URL changes channel IDs. You may need to re-add favourites and recordings.'
if (-not $Apply) {
    Write-Host 'No files changed. Stop Jellyfin, then repeat with -Apply to save.'
    return
}
# Never stop anything: refuse writes while a service or tray/server process is active.
$service = Get-Service -Name JellyfinServer -ErrorAction SilentlyContinue
if (($service -and $service.Status -ne 'Stopped') -or
    (Get-Process -Name jellyfin,Jellyfin.Windows.Tray -ErrorAction SilentlyContinue)) {
    throw 'Stop the JellyfinServer service and Jellyfin server/tray processes before applying. No changes made.'
}
$current = [IO.File]::ReadAllBytes($ConfigPath)
if ([Convert]::ToBase64String($current) -cne [Convert]::ToBase64String($original)) {
    throw 'Configuration changed since validation; rerun the script. No changes made.'
}
$backup = "$ConfigPath.bak-$([Guid]::NewGuid().ToString('N'))"
$temp = "$ConfigPath.tmp-$([Guid]::NewGuid().ToString('N'))"
try {
    $xml.Save($temp)
    [IO.File]::Replace($temp, $ConfigPath, $backup)
} catch {
    throw 'Could not save the configuration. Check file permissions and available space.'
} finally {
    if ([IO.File]::Exists($temp)) { [IO.File]::Delete($temp) }
}
Write-Host 'Saved configuration and backup. Start Jellyfin yourself, then run Refresh Guide in the dashboard.'
