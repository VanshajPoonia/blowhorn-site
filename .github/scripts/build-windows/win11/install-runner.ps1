<#
Installs the pinned GitHub Actions runner into the win11 runner folder for build-windows.yml's
win11 path. `make win11-runner-setup` (win11_runner.py setup) copies this file there and runs it
over ssh as the user whose profile is on W:.

It downloads actions-runner-win-x64-<Version>.zip from github.com/actions/runner's release, checks
its SHA-256 against the pin below, extracts it with tar.exe and deletes the zip. A folder that
already holds this version is left as it is; another version's bin and externals are replaced and
its _work folder (checkouts) is kept. Nothing is written outside the folder, which must be on W:,
and nothing is registered: each build registers its own one-time JIT runner (run-once.ps1).

To move to a new runner release, change $Version and $Sha256 together (the release notes list the
SHA-256 of actions-runner-win-x64-<version>.zip) and run make win11-runner-setup again.
#>
param(
  [string]$Root = 'W:\blowhorn-site-runner'
)
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'

$Version = '2.338.2'
$Sha256 = 'a1f17aa987fc8158bc7521d284912267a0d01b7c2c4684b33c86783b5e8221cc'

# The listener's product version, without the commit it carries after a + (2.338.2+d1eb12d...).
function Get-RunnerVersion([string]$Path) {
  return ((Get-Item -LiteralPath $Path).VersionInfo.ProductVersion -split '\+')[0]
}

if (-not $Root.StartsWith('W:\', [StringComparison]::OrdinalIgnoreCase)) {
  Write-Output "win11 runner setup: the runner folder must be on W:, not $Root"
  exit 2
}
$listener = Join-Path $Root 'bin\Runner.Listener.exe'
$running = @(Get-Process -Name Runner.Listener, Runner.Worker -ErrorAction SilentlyContinue | Where-Object { $_.Path -like "$Root\*" })
if ($running.Count -gt 0) {
  Write-Output "win11 runner setup: a runner from $Root is running (pid $($running.Id -join ', ')); try again once it is done"
  exit 1
}
if (Test-Path -LiteralPath $listener) {
  $installed = Get-RunnerVersion $listener
  if ($installed -eq $Version) {
    Write-Output "win11 runner setup: $Root already holds runner $Version"
    exit 0
  }
  Write-Output "win11 runner setup: replacing runner $installed with $Version (keeping _work)"
  foreach ($part in 'bin', 'externals') {
    $path = Join-Path $Root $part
    if (Test-Path -LiteralPath $path) { Remove-Item -LiteralPath $path -Recurse -Force }
  }
}

New-Item -ItemType Directory -Force -Path $Root | Out-Null
$zip = Join-Path $Root "actions-runner-win-x64-$Version.zip"
try {
  & curl.exe --fail --silent --show-error --location --output $zip "https://github.com/actions/runner/releases/download/v$Version/actions-runner-win-x64-$Version.zip"
  if ($LASTEXITCODE -ne 0) { throw "the download failed (curl exit $LASTEXITCODE)" }
  $actual = (Get-FileHash -Algorithm SHA256 -LiteralPath $zip).Hash.ToLowerInvariant()
  if ($actual -ne $Sha256) { throw "the download's SHA-256 is $actual, not the pinned $Sha256" }
  & tar.exe -xf $zip -C $Root
  if ($LASTEXITCODE -ne 0) { throw "extracting the runner failed (tar exit $LASTEXITCODE)" }
} catch {
  Write-Output "win11 runner setup: $($_.Exception.Message)"
  exit 1
} finally {
  if (Test-Path -LiteralPath $zip) { Remove-Item -LiteralPath $zip -Force }
}
$installed = Get-RunnerVersion $listener
if ($installed -ne $Version) {
  Write-Output "win11 runner setup: the extracted runner reads $installed, not $Version"
  exit 1
}
Write-Output "win11 runner setup: runner $Version installed in $Root (SHA-256 checked)"
