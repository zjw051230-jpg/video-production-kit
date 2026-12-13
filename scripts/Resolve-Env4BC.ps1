[CmdletBinding()]
param(
  [string]$InstallRoot = '',
  [string]$LocalPackage = '',
  [switch]$Offline
)

$ErrorActionPreference = 'Stop'

function Get-InstallStatePath([string]$Root) {
  return Join-Path $Root 'install-state.json'
}

function Test-EnvironmentReady([string]$Root) {
  $statePath = Get-InstallStatePath $Root
  if (-not (Test-Path -LiteralPath $statePath -PathType Leaf)) { return $false }
  try { $state = Get-Content -Raw -Encoding UTF8 -LiteralPath $statePath | ConvertFrom-Json } catch { return $false }
  if ($state.material_directories_touched -and @($state.material_directories_touched).Count -gt 0) { return $false }
  $cc = [string]$state.cc_switch.path
  $api = [string]$state.seedance_api_tool.path
  return (-not [string]::IsNullOrWhiteSpace($cc)) -and (Test-Path -LiteralPath $cc -PathType Leaf) -and
    (-not [string]::IsNullOrWhiteSpace($api)) -and (Test-Path -LiteralPath $api -PathType Leaf) -and
    [bool](Get-Command py -ErrorAction SilentlyContinue) -and [bool](Get-Command ffmpeg -ErrorAction SilentlyContinue)
}

function Get-ExpectedHash([string]$HashFile) {
  if (-not (Test-Path -LiteralPath $HashFile -PathType Leaf)) { return $null }
  $line = (Get-Content -LiteralPath $HashFile -Encoding ASCII | Select-Object -First 1).Trim()
  if ($line -match '^([A-Fa-f0-9]{64})(?:\s+|$)') { return $Matches[1].ToUpperInvariant() }
  return $null
}

function Install-TrustedPackage([string]$ZipPath, [string]$HashPath, [string]$TargetRoot) {
  if (-not (Test-Path -LiteralPath $ZipPath -PathType Leaf)) { throw '指定的 media-production-env 安装包不存在。' }
  $expected = Get-ExpectedHash $HashPath
  if (-not $expected) { throw 'media-production-env 安装包缺少有效 SHA-256，拒绝安装。' }
  $actual = (Get-FileHash -Algorithm SHA256 -LiteralPath $ZipPath).Hash
  if ($actual -ne $expected) { throw 'media-production-env SHA-256 校验失败，拒绝安装。' }
  $temp = Join-Path ([IO.Path]::GetTempPath()) ('media-production-env-' + [guid]::NewGuid().ToString('N'))
  New-Item -ItemType Directory -Path $temp | Out-Null
  try {
    Expand-Archive -LiteralPath $ZipPath -DestinationPath $temp
    $manifestPath = Join-Path $temp 'manifest.json'
    $installer = Join-Path $temp 'install.ps1'
    if (-not (Test-Path -LiteralPath $manifestPath -PathType Leaf) -or -not (Test-Path -LiteralPath $installer -PathType Leaf)) {
      throw 'media-production-env 包结构无效。'
    }
    $manifest = Get-Content -Raw -Encoding UTF8 $manifestPath | ConvertFrom-Json
    if ($manifest.name -notin @('media-production-env', 'env4BC') -or
        $manifest.update_policy -ne 'repair-missing-only' -or
        $manifest.material_policy -ne 'never-touch-user-materials') {
      throw 'media-production-env 安全清单无效。'
    }
    $forbidden = Get-ChildItem -Recurse -Force -File $temp | Where-Object {
      $_.Name -match '(?i)cc-switch\.db|credentials\.json|doubao_api_config\.json|providers\.json|\.env$|\.sqlite|\.db-(wal|shm)$'
    }
    if ($forbidden) { throw 'media-production-env 包含用户数据或密钥文件，拒绝安装。' }
    $installArgs = @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', $installer, '-InstallRoot', $TargetRoot)
    if ($InstallRoot) { $installArgs += @('-CcSwitchRoot', (Join-Path $TargetRoot 'cc-switch'), '-ShortcutRoot', (Join-Path $TargetRoot 'shortcuts')) }
    & powershell.exe @installArgs
    if ($LASTEXITCODE -ne 0) { throw 'media-production-env 安装失败。' }
  } finally {
    if (Test-Path -LiteralPath $temp) { Remove-Item -LiteralPath $temp -Recurse -Force }
  }
}

$localAppData = if ($env:LOCALAPPDATA) { $env:LOCALAPPDATA } else { [Environment]::GetFolderPath('LocalApplicationData') }
$canonicalRoot = Join-Path $localAppData 'media-production-env'
$legacyRoot = Join-Path $localAppData 'env4BC'
$targetRoot = if ($InstallRoot) { [IO.Path]::GetFullPath($InstallRoot) } else { $canonicalRoot }

# An explicitly selected bundle is a trust decision. Reject it immediately when
# its file, checksum, manifest, or install step is invalid; never fall through.
$explicitPackage = ''
if (-not [string]::IsNullOrWhiteSpace($LocalPackage)) {
  $explicitPackage = $LocalPackage
} elseif (-not [string]::IsNullOrWhiteSpace($env:MEDIA_ENV_PACKAGE)) {
  $explicitPackage = $env:MEDIA_ENV_PACKAGE
} elseif (-not [string]::IsNullOrWhiteSpace($env:ENV4BC_PACKAGE)) {
  $explicitPackage = $env:ENV4BC_PACKAGE
}

if ($explicitPackage) {
  $explicitPackage = [IO.Path]::GetFullPath($explicitPackage)
  Install-TrustedPackage -ZipPath $explicitPackage -HashPath "$explicitPackage.sha256" -TargetRoot $targetRoot
  if (Test-EnvironmentReady $targetRoot) {
    Write-Output "MEDIA_ENV_READY:local:$explicitPackage"
    exit 0
  }
  throw 'media-production-env 本地安装后仍未就绪，请联系维护人员处理。'
}

if ($InstallRoot) {
  if (Test-EnvironmentReady $targetRoot) { Write-Output 'MEDIA_ENV_READY:installed'; exit 0 }
} else {
  if (Test-EnvironmentReady $canonicalRoot) { Write-Output 'MEDIA_ENV_READY:installed:media-production-env'; exit 0 }
  if (Test-EnvironmentReady $legacyRoot) { Write-Output 'MEDIA_ENV_READY:installed:env4BC'; exit 0 }
}

$mode = if ($Offline) { '离线模式下' } else { '当前' }
throw "环境资源不足，$mode未找到已安装或经 SHA-256 校验的显式本地 media-production-env 安装包。流程已停止，请联系维护人员处理。"
