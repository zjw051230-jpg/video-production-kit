[CmdletBinding()]
param(
  [string]$TestRoot = ''
)

$ErrorActionPreference = 'Stop'
$packageRoot = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..'))
$providedTestRoot = -not [string]::IsNullOrWhiteSpace($TestRoot)
if ($providedTestRoot) {
  $TestRoot = [IO.Path]::GetFullPath($TestRoot)
  if (Test-Path -LiteralPath $TestRoot) { throw "测试目录已存在，拒绝清理或覆盖：$TestRoot" }
} else {
  $TestRoot = Join-Path ([IO.Path]::GetTempPath()) ('video-production-kit-test-' + [guid]::NewGuid().ToString('N'))
}

$oldLocalAppData = $env:LOCALAPPDATA
$oldMediaPackage = $env:MEDIA_ENV_PACKAGE
$oldLegacyPackage = $env:ENV4BC_PACKAGE
$oldPath = $env:PATH
$testExitCode = 0

function Invoke-PowerShellFile {
  param([string]$Path, [string[]]$Arguments = @())
  $previous = $ErrorActionPreference
  $ErrorActionPreference = 'Continue'
  try {
    $output = & powershell.exe -NoProfile -ExecutionPolicy Bypass -File $Path @Arguments 2>&1
    $code = $LASTEXITCODE
  } finally {
    $ErrorActionPreference = $previous
  }
  return [pscustomobject]@{ ExitCode = $code; Output = @($output | ForEach-Object { [string]$_ }) }
}

function New-ReadyEnvironment {
  param([string]$Root)
  New-Item -ItemType Directory -Force -Path $Root | Out-Null
  $ccSwitch = Join-Path $Root 'cc-switch.exe'
  $apiTool = Join-Path $Root 'seedance-api-tool.exe'
  [IO.File]::WriteAllText($ccSwitch, 'smoke-test')
  [IO.File]::WriteAllText($apiTool, 'smoke-test')
  $state = [ordered]@{
    material_directories_touched = @()
    cc_switch = [ordered]@{ path = $ccSwitch }
    seedance_api_tool = [ordered]@{ path = $apiTool }
  }
  $state | ConvertTo-Json -Depth 5 | Set-Content -LiteralPath (Join-Path $Root 'install-state.json') -Encoding UTF8
}

function Assert-CommandPassed {
  param([string]$Name, $Result)
  if ($Result.ExitCode -ne 0) {
    throw "$Name failed (exit $($Result.ExitCode)):`n$($Result.Output -join "`n")"
  }
}

try {
  New-Item -ItemType Directory -Force -Path $TestRoot | Out-Null
  if (-not (Get-Command py -ErrorAction SilentlyContinue)) { throw 'Windows smoke test requires the Python launcher (py).' }

  $localAppData = Join-Path $TestRoot 'local-app-data'
  $env:LOCALAPPDATA = $localAppData
  $env:MEDIA_ENV_PACKAGE = ''
  $env:ENV4BC_PACKAGE = ''
  $fakeBin = Join-Path $TestRoot 'bin'
  New-Item -ItemType Directory -Force -Path $fakeBin | Out-Null
  [IO.File]::WriteAllText((Join-Path $fakeBin 'ffmpeg.cmd'), "@echo off`r`nexit /b 0`r`n")
  $env:PATH = "$fakeBin$([IO.Path]::PathSeparator)$oldPath"

  $canonicalEnvironment = Join-Path $localAppData 'media-production-env'
  $legacyEnvironment = Join-Path $localAppData 'env4BC'
  New-ReadyEnvironment $canonicalEnvironment
  $resolver = Join-Path $packageRoot 'scripts\Resolve-Env4BC.ps1'
  $canonicalLookup = Invoke-PowerShellFile -Path $resolver
  Assert-CommandPassed -Name 'canonical environment lookup' -Result $canonicalLookup
  if (($canonicalLookup.Output -join "`n") -notmatch 'MEDIA_ENV_READY:installed:media-production-env') {
    throw 'Canonical media-production-env lookup did not win.'
  }

  Remove-Item -LiteralPath $canonicalEnvironment -Recurse -Force
  New-ReadyEnvironment $legacyEnvironment
  $legacyLookup = Invoke-PowerShellFile -Path $resolver
  Assert-CommandPassed -Name 'legacy environment lookup' -Result $legacyLookup
  if (($legacyLookup.Output -join "`n") -notmatch 'MEDIA_ENV_READY:installed:env4BC') {
    throw 'Legacy env4BC lookup was not accepted.'
  }

  $env:MEDIA_ENV_PACKAGE = Join-Path $TestRoot 'invalid-explicit-package.zip'
  $env:ENV4BC_PACKAGE = Join-Path $TestRoot 'fallback-package.zip'
  $invalidExplicit = Invoke-PowerShellFile -Path $resolver
  if ($invalidExplicit.ExitCode -eq 0 -or (($invalidExplicit.Output -join "`n") -match 'MEDIA_ENV_READY:installed')) {
    throw 'An invalid explicit environment bundle did not fail closed.'
  }
  $env:MEDIA_ENV_PACKAGE = ''
  $env:ENV4BC_PACKAGE = ''

  New-ReadyEnvironment $canonicalEnvironment
  $workspace = Join-Path $TestRoot 'workspace'
  $codexHome = Join-Path $TestRoot 'codex-home'
  $installer = Join-Path $packageRoot 'install.ps1'
  $install = Invoke-PowerShellFile -Path $installer -Arguments @(
    '-WorkspaceRoot', $workspace,
    '-CodexHome', $codexHome,
    '-ProjectName', 'Smoke Project'
  )
  Assert-CommandPassed -Name 'fresh install' -Result $install

  $project = Join-Path $workspace '项目资源\1.projects\Smoke Project'
  $safeFixture = Join-Path $project 'safe-fixture.txt'
  [IO.File]::WriteAllText($safeFixture, 'safe snapshot fixture')
  $secretFixtures = @(
    (Join-Path $project '.codex\secret-probe.txt'),
    (Join-Path $project 'credentials.json'),
    (Join-Path $project 'doubao_api_config.json'),
    (Join-Path $project '.env'),
    (Join-Path $project '.git\private-probe.txt'),
    (Join-Path $project '4.apis\private-probe.txt'),
    (Join-Path $project 'apis\private-probe.txt'),
    (Join-Path $project 'private.lock'),
    (Join-Path $project 'private.tmp'),
    (Join-Path $project 'private.part'),
    (Join-Path $project 'private.pyc'),
    (Join-Path $project '__pycache__\private.pyc')
  )
  foreach ($fixture in $secretFixtures) {
    $parent = Split-Path -Parent $fixture
    New-Item -ItemType Directory -Force -Path $parent | Out-Null
    [IO.File]::WriteAllText($fixture, 'synthetic exclusion fixture')
  }

  $protectedFixtures = @(
    (Join-Path $workspace '项目资源\1.projects\Smoke Project\protected-project.bin'),
    (Join-Path $workspace '项目资源\2.submission\Smoke Project\protected-submission.bin'),
    (Join-Path $workspace '项目资源\4.apis\seedance\protected-api.bin'),
    (Join-Path $workspace '项目资源\5.summary\Smoke Project\protected-summary.bin'),
    (Join-Path $workspace '项目资源\6.snapshot\Smoke Project\protected-snapshot.bin')
  )
  $protectedDigests = @{}
  foreach ($fixture in $protectedFixtures) {
    New-Item -ItemType Directory -Force -Path (Split-Path -Parent $fixture) | Out-Null
    [IO.File]::WriteAllText($fixture, "protected:$([guid]::NewGuid().ToString('N'))")
    $protectedDigests[$fixture] = (Get-FileHash -Algorithm SHA256 -LiteralPath $fixture).Hash
  }

  $layoutRecordPath = Join-Path $workspace '视频本体\02_任务索引\本体资源分层.json'
  $layoutRecord = Get-Content -LiteralPath $layoutRecordPath -Raw -Encoding UTF8 | ConvertFrom-Json
  if (-not $layoutRecord.migrated_legacy) { throw 'Fresh install did not record the initial layout setup.' }

  $update = Invoke-PowerShellFile -Path $installer -Arguments @(
    '-WorkspaceRoot', $workspace,
    '-CodexHome', $codexHome,
    '-UpdateOnly',
    '-Force'
  )
  Assert-CommandPassed -Name 'repeat UpdateOnly install' -Result $update

  $layoutRecord = Get-Content -LiteralPath $layoutRecordPath -Raw -Encoding UTF8 | ConvertFrom-Json
  if ($layoutRecord.migrated_legacy) { throw 'UpdateOnly triggered legacy migration.' }
  foreach ($fixture in $protectedFixtures) {
    $currentDigest = (Get-FileHash -Algorithm SHA256 -LiteralPath $fixture).Hash
    if ($currentDigest -ne $protectedDigests[$fixture]) { throw "UpdateOnly changed protected fixture: $fixture" }
  }

  $updateStatePath = Join-Path $workspace '.video-production-kit\update-source.json'
  $updateState = Get-Content -LiteralPath $updateStatePath -Raw -Encoding UTF8 | ConvertFrom-Json
  if ($updateState.repository -ne 'https://github.com/zjw051230-jpg/video-production-kit') {
    throw 'Update state does not record the canonical repository.'
  }

  $snapshotScript = Join-Path $codexHome 'skills\manage-video-production\scripts\snapshot-project.ps1'
  $snapshot = Invoke-PowerShellFile -Path $snapshotScript -Arguments @(
    '-WorkspaceRoot', $workspace,
    '-Project', 'Smoke Project',
    '-TaskId', 'T20261214-000001',
    '-TaskDate', '2026-12-14',
    '-Summary', 'InstallSmoke',
    '-Label', 'before'
  )
  Assert-CommandPassed -Name 'snapshot exclusion smoke test' -Result $snapshot
  $snapshotPath = ($snapshot.Output | Select-Object -Last 1).Trim()
  if (-not (Test-Path -LiteralPath $snapshotPath -PathType Container)) { throw 'Snapshot directory was not created.' }
  $snapshotProject = Join-Path $snapshotPath 'project'
  if (-not (Test-Path -LiteralPath (Join-Path $snapshotProject 'safe-fixture.txt') -PathType Leaf)) {
    throw 'Snapshot omitted an ordinary project file.'
  }
  foreach ($excluded in @('.codex', '.git', '4.apis', 'apis', 'credentials.json', 'doubao_api_config.json', '.env', '__pycache__')) {
    if (Test-Path -LiteralPath (Join-Path $snapshotProject $excluded)) { throw "Snapshot included excluded path: $excluded" }
  }
  foreach ($excludedFile in @('private.lock', 'private.tmp', 'private.part', 'private.pyc')) {
    if (Test-Path -LiteralPath (Join-Path $snapshotProject $excludedFile)) { throw "Snapshot included excluded file: $excludedFile" }
  }

  Write-Output "TEST PASSED: $TestRoot"
} catch {
  $testExitCode = 1
  Write-Error $_
} finally {
  $env:LOCALAPPDATA = $oldLocalAppData
  $env:MEDIA_ENV_PACKAGE = $oldMediaPackage
  $env:ENV4BC_PACKAGE = $oldLegacyPackage
  $env:PATH = $oldPath
  if (-not $providedTestRoot -and (Test-Path -LiteralPath $TestRoot)) {
    Remove-Item -LiteralPath $TestRoot -Recurse -Force
  }
}

if ($testExitCode -ne 0) { exit $testExitCode }
