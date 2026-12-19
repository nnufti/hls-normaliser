$ErrorActionPreference = 'Stop'
$scriptPath = Join-Path $PSScriptRoot '..\scripts\switch-tuner.ps1'
$fixtureDir = Join-Path ([IO.Path]::GetTempPath()) ('switch-tuner-test-' + [Guid]::NewGuid())
[void][IO.Directory]::CreateDirectory($fixtureDir)
$config = Join-Path $fixtureDir 'livetv.xml'
$fixture = @'
<LiveTvOptions>
  <TunerHosts>
    <TunerHostInfo>
      <Type>m3u</Type><Url>https://source.test/secret-a</Url>
      <AllowStreamSharing>true</AllowStreamSharing><IgnoreDts>true</IgnoreDts>
    </TunerHostInfo>
    <TunerHostInfo>
      <Type>m3u</Type><Url>https://source.test/secret-b</Url>
      <AllowStreamSharing>true</AllowStreamSharing><IgnoreDts>false</IgnoreDts>
    </TunerHostInfo>
  </TunerHosts>
  <Other>preserve</Other>
</LiveTvOptions>
'@
function Assert($condition, $message) { if (-not $condition) { throw $message } }
function ExpectFailure($arguments, $expected) {
    try { & $scriptPath @arguments; throw 'Expected rejection.' }
    catch { Assert ($_.Exception.Message -like "*$expected*") "Unexpected error: $($_.Exception.Message)" }
}
# These mocks ensure the check never queries or controls the actual Jellyfin installation.
function Get-Service { param($Name, $ErrorAction) [pscustomobject]@{ Status = $testState.ServiceStatus } }
function Get-Process { param($Name, $ErrorAction) if ($testState.ProcessRunning) { [pscustomobject]@{ Id = 123 } } }
$testState = @{ ServiceStatus = 'Stopped'; ProcessRunning = $false }
try {
    [IO.File]::WriteAllText($config, $fixture)
    $argsForScript = @{ ConfigPath = $config; Url = 'http://localhost:8555/playlist.m3u' }
    ExpectFailure $argsForScript 'Selection matched 2'
    $argsForScript.CurrentUrl = 'https://source.test/missing-secret'
    ExpectFailure $argsForScript 'Selection matched 0'
    $argsForScript.CurrentUrl = 'https://source.test/secret-a'
    $output = (& $scriptPath @argsForScript 6>&1 3>&1 | Out-String)
    Assert ($output.Contains('Ignore DTS is enabled')) 'Missing Ignore DTS warning.'
    Assert (-not $output.Contains('secret-a')) 'Output leaked source URL.'
    Assert (-not $output.Contains('localhost')) 'Output leaked destination URL.'
    Assert ([IO.File]::ReadAllText($config) -ceq $fixture) 'Dry run changed configuration.'
    Assert (@(Get-ChildItem $fixtureDir).Count -eq 1) 'Dry run created files.'
    $argsForScript.Apply = $true
    $testState.ServiceStatus = 'Running'
    ExpectFailure $argsForScript 'Stop the JellyfinServer'
    $testState.ServiceStatus = 'Stopped'
    $testState.ProcessRunning = $true
    ExpectFailure $argsForScript 'Stop the JellyfinServer'
    Assert ([IO.File]::ReadAllText($config) -ceq $fixture) 'Rejection changed configuration.'
    $testState.ProcessRunning = $false
    & $scriptPath @argsForScript
    [xml]$result = [IO.File]::ReadAllText($config)
    [xml]$before = $fixture
    Assert ($result.LiveTvOptions.TunerHosts.TunerHostInfo[0].Url -eq $argsForScript.Url) 'Wrong URL.'
    Assert ($result.LiveTvOptions.TunerHosts.TunerHostInfo[0].AllowStreamSharing -eq 'false') 'Sharing should default off.'
    Assert ($result.LiveTvOptions.TunerHosts.TunerHostInfo[0].IgnoreDts -eq 'true') 'IgnoreDts changed.'
    Assert ($result.LiveTvOptions.TunerHosts.TunerHostInfo[1].OuterXml -ceq $before.LiveTvOptions.TunerHosts.TunerHostInfo[1].OuterXml) 'Other tuner changed.'
    $backup = @(Get-ChildItem $fixtureDir -Filter '*.bak-*')
    Assert ($backup.Count -eq 1) 'Missing backup.'
    Assert ([IO.File]::ReadAllText($backup[0].FullName) -ceq $fixture) 'Backup differs.'
    $argsForScript.CurrentUrl = $argsForScript.Url
    $argsForScript.AllowStreamSharing = $true
    & $scriptPath @argsForScript
    [xml]$result = [IO.File]::ReadAllText($config)
    Assert ($result.LiveTvOptions.TunerHosts.TunerHostInfo[0].AllowStreamSharing -eq 'true') 'Explicit sharing ignored.'
    $argsForScript.Url = 'file:///invalid'
    ExpectFailure $argsForScript 'absolute HTTP'
    $argsForScript.Url = 'http://localhost:8555/playlist.m3u'
    [IO.File]::WriteAllText($config, $fixture.Replace('secret-b', 'secret-a'))
    $argsForScript.CurrentUrl = 'https://source.test/secret-a'
    ExpectFailure $argsForScript 'Selection matched 2'
    [IO.File]::WriteAllText($config, '<broken secret="private-token"')
    ExpectFailure $argsForScript 'Unable to read a valid'
    Write-Host 'Tuner selection, dry run, process guards, URL privacy, backup and preservation passed.'
} finally {
    # Delete only the uniquely created fixture directory, never a supplied path.
    [IO.Directory]::Delete($fixtureDir, $true)
}
