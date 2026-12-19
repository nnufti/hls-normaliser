# Points Jellyfin's M3U Live TV tuner at a new URL and restarts Jellyfin so it takes effect.
#   Switch to proxy : powershell -ExecutionPolicy Bypass -File switch-tuner.ps1 -Url http://localhost:8555/playlist.m3u
#   Roll back       : powershell -ExecutionPolicy Bypass -File switch-tuner.ps1 -Url https://i.mjh.nz/au/Sydney/raw-tv.m3u8
# Jellyfin only reads livetv.xml at startup, so this stops the tray app + server, edits the file,
# makes sure "Refresh Guide" also runs at startup (channel IDs change with the URL, so the guide
# must be rebuilt straight away), then starts the tray app again (which starts the server).
# -AllowStreamSharing (switch, default off): leave it off with the proxy. With sharing on, Jellyfin copies a .ts URL into a
# growing file that clients direct-play, which Wholphin/ExoPlayer handles badly (buffering, jumps).
# With it off, Jellyfin's ffmpeg remuxes the stream to HLS as it always did for .m3u8 URLs.
# Changing this does not change channel IDs (only the URL does).
param([Parameter(Mandatory)][string]$Url, [switch]$AllowStreamSharing)
$ErrorActionPreference = 'Stop'
$cfgDir = 'C:\ProgramData\Jellyfin\Server\config'
$xmlPath = Join-Path $cfgDir 'livetv.xml'
$tray = 'C:\Program Files\Jellyfin\Server\jellyfin-windows-tray\Jellyfin.Windows.Tray.exe'
$refreshGuideTriggers = Join-Path $cfgDir 'ScheduledTasks\bea9b218-c97b-bf98-c5dc-1303bdb9a0ca.js'

Copy-Item $xmlPath "$xmlPath.bak-$(Get-Date -Format yyyyMMdd-HHmmss)"

Write-Host 'Stopping Jellyfin...'
Get-Process Jellyfin.Windows.Tray -ErrorAction SilentlyContinue | Stop-Process -Force
$srv = Get-Process jellyfin -ErrorAction SilentlyContinue
if ($srv) { $srv | Stop-Process -Force; $srv | Wait-Process -Timeout 60 }
# A force-stopped Jellyfin leaves its ffmpeg children running on their own, downloading streams
# nobody watches, forever. With Jellyfin down, every ffmpeg from its install folder is one of those.
Get-CimInstance Win32_Process -Filter "Name='ffmpeg.exe'" |
    Where-Object { $_.ExecutablePath -like 'C:\Program Files\Jellyfin\Server\*' } |
    ForEach-Object { Write-Host "Stopping leftover Jellyfin ffmpeg (PID $($_.ProcessId))"; Stop-Process -Id $_.ProcessId -Force }

$xml = [xml](Get-Content $xmlPath -Raw)
$tuners = @($xml.LiveTvOptions.TunerHosts.TunerHostInfo | Where-Object { $_.Type -eq 'm3u' })
if ($tuners.Count -ne 1) { throw "Expected exactly one m3u tuner, found $($tuners.Count)" }
Write-Host "Tuner URL: $($tuners[0].Url) -> $Url"
$tuners[0].Url = $Url
Write-Host "AllowStreamSharing: $($tuners[0].AllowStreamSharing) -> $(([bool]$AllowStreamSharing).ToString().ToLower())"
$tuners[0].AllowStreamSharing = ([bool]$AllowStreamSharing).ToString().ToLower()
$xml.Save($xmlPath)

# Refresh Guide: keep the default 24h interval, add a startup trigger
'[{"Type":"StartupTrigger"},{"Type":"IntervalTrigger","IntervalTicks":864000000000}]' |
    Set-Content -Path $refreshGuideTriggers -Encoding ascii -NoNewline

Write-Host 'Starting Jellyfin...'
Start-Process $tray
Start-Sleep 20
if (-not (Get-Process jellyfin -ErrorAction SilentlyContinue)) {
    Write-Host 'Tray app did not start the server; starting it directly.'
    Start-Process 'C:\Program Files\Jellyfin\Server\jellyfin.exe' -ArgumentList '--datadir "C:\ProgramData\Jellyfin\Server"' -WindowStyle Hidden
}
$deadline = (Get-Date).AddMinutes(3)
do {
    Start-Sleep 3
    try { $ok = (Invoke-WebRequest http://localhost:8096/System/Info/Public -UseBasicParsing -TimeoutSec 5).StatusCode -eq 200 } catch { $ok = $false }
} until ($ok -or (Get-Date) -gt $deadline)
if (-not $ok) { throw 'Jellyfin did not come back within 3 minutes - check the tray app' }
Write-Host 'Jellyfin is up; Refresh Guide runs at startup (takes a minute or two).'
