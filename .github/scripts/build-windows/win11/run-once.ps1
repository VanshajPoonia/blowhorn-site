<#
Runs one build-windows.yml job on win11 through a one-time just-in-time (JIT) runner, then exits.

`make win11-build` (win11_runner.py build) copies this file into the runner folder and pipes the
JIT config GitHub generated for one run into this script's standard input over ssh. The config is
read into this process's environment as ACTIONS_RUNNER_INPUT_JITCONFIG, the runner's own way to
take its --jitconfig option, and removed again as soon as the runner has started: the runner reads
it and drops it from its environment, so no step sees it. It is never written to a file, put on a
command line or printed. The runner registers under the one label it was given, takes the one job
that asks for that label, and deregisters (a JIT runner is ephemeral).

The runner and its job run as this ssh user, whose profile is on W:. Everything the job writes goes
to W:: TEMP and TMP, the tool cache, the npm cache and pnpm store, CARGO_HOME, RUSTUP_HOME,
CARGO_TARGET_DIR, the electron caches and the runner's own _work and _diag folders. No signing
variable reaches the runner, and the job-started hook (job-started.ps1) refuses, before any step,
every job but a workflow_dispatch of build-windows.yml's win11 job in blowhorn-ai/blowhorn-site.

One build at a time: a machine-wide mutex (Global\BlowhornWin11Runner) is held from the first
check until the last cleanup, so a second run for another ref refuses instead of deleting this
run's registration files.

The runner is stopped after -MaxMinutes (the job's own cap is 40). Exit code: the runner's.
#>
param(
  [string]$Root = 'W:\blowhorn-site-runner',
  [int]$MaxMinutes = 75
)
$ErrorActionPreference = 'Stop'

function Stop-Leftovers {
  $left = @(Get-Process -Name Runner.Listener, Runner.Worker -ErrorAction SilentlyContinue | Where-Object { $_.Path -like "$Root\*" })
  foreach ($process in $left) {
    Write-Output "win11 runner: stopping leftover $($process.ProcessName) (pid $($process.Id))"
    & taskkill.exe /F /T /PID $process.Id | Out-Null
  }
  # A JIT runner keeps its registration in these files while it runs; a killed one leaves them behind.
  foreach ($name in '.runner', '.credentials', '.credentials_rsaparams') {
    $path = Join-Path $Root $name
    if (Test-Path -LiteralPath $path) {
      Remove-Item -LiteralPath $path -Force
      Write-Output "win11 runner: removed the runner's $name file"
    }
  }
}

$profileDir = $env:USERPROFILE
if (-not $profileDir -or -not $profileDir.StartsWith('W:\', [StringComparison]::OrdinalIgnoreCase)) {
  Write-Output "win11 runner: this user's profile must be on W:, not $profileDir"
  exit 2
}
if (-not $Root.StartsWith('W:\', [StringComparison]::OrdinalIgnoreCase)) {
  Write-Output "win11 runner: the runner folder must be on W:, not $Root"
  exit 2
}
$listener = Join-Path $Root 'bin\Runner.Listener.exe'
$hook = Join-Path $Root 'job-started.ps1'
$git = Join-Path $env:ProgramFiles 'Git'
$need = @{
  'the runner (make win11-runner-setup)' = $listener
  'the job-started hook' = $hook
  'Git Bash' = (Join-Path $git 'bin\bash.exe')
  'rustup' = (Join-Path $profileDir '.cargo\bin\rustup.exe')
  'the Python launcher' = (Join-Path $profileDir 'AppData\Local\Python\bin\python3.exe')
}
foreach ($item in $need.GetEnumerator()) {
  if (-not (Test-Path -LiteralPath $item.Value)) {
    Write-Output "win11 runner: $($item.Key) is missing ($($item.Value))"
    exit 2
  }
}
# One build at a time on this machine, whatever the product refs: the workflow's concurrency group
# is per ref, and a process check alone is check-then-act. The mutex is held from before the first
# check until the last cleanup (an abandoned one, from a killed run, is taken over).
$mutex = New-Object System.Threading.Mutex($false, 'Global\BlowhornWin11Runner')
$held = $false
try { $held = $mutex.WaitOne(0) } catch [System.Threading.AbandonedMutexException] { $held = $true }
if (-not $held) {
  $mutex.Dispose()
  Write-Output 'win11 runner: another build holds the runner lock; one build at a time'
  exit 1
}
try {
  if (@(Get-Process -Name Runner.Listener -ErrorAction SilentlyContinue | Where-Object { $_.Path -like "$Root\*" }).Count -gt 0) {
    Write-Output "win11 runner: a runner from $Root is already running; one build at a time"
    exit 1
  }
  Stop-Leftovers

  $config = [Console]::In.ReadToEnd().Trim()
  if ($config.Length -lt 100 -or $config -notmatch '^[A-Za-z0-9+/=]+$') {
    Write-Output 'win11 runner: no JIT config on standard input'
    exit 2
  }

  # The job's environment: caches and temporary files on W:, the build tools first, no signing
  # variable and no GitHub token. Process scope only; nothing is written to the user's settings.
  foreach ($name in 'CSC_LINK', 'CSC_KEY_PASSWORD', 'WIN_CSC_LINK', 'WIN_CSC_KEY_PASSWORD', 'CSC_NAME', 'BLOWHORN_DIAGNOSTICS_KEY', 'GH_TOKEN', 'GITHUB_TOKEN') {
    Remove-Item -LiteralPath "Env:$name" -ErrorAction SilentlyContinue
  }
  $env:CSC_IDENTITY_AUTO_DISCOVERY = 'false'
  $env:TEMP = 'W:\cache\temp'
  $env:TMP = 'W:\cache\temp'
  $env:RUNNER_TOOL_CACHE = 'W:\cache\_tool'
  $env:AGENT_TOOLSDIRECTORY = 'W:\cache\_tool'
  $env:npm_config_cache = 'W:\cache\npm'
  $env:npm_config_store_dir = 'W:\cache\pnpm-store'
  $env:PNPM_HOME = 'W:\cache\pnpm'
  $env:CARGO_HOME = Join-Path $profileDir '.cargo'
  $env:RUSTUP_HOME = Join-Path $profileDir '.rustup'
  $env:CARGO_TARGET_DIR = 'W:\cache\cargo-target'
  $env:ELECTRON_BUILDER_CACHE = Join-Path $profileDir 'AppData\Local\electron-builder\Cache'
  $env:electron_config_cache = Join-Path $profileDir 'AppData\Local\electron\Cache'
  $env:ACTIONS_RUNNER_HOOK_JOB_STARTED = $hook
  $system = $env:SystemRoot
  $env:PATH = @(
    (Join-Path $profileDir '.cargo\bin'),
    (Join-Path $profileDir 'AppData\Local\Python\bin'),
    (Join-Path $git 'cmd'), (Join-Path $git 'bin'), (Join-Path $git 'usr\bin'),
    (Join-Path $system 'System32'), $system, (Join-Path $system 'System32\Wbem'),
    (Join-Path $system 'System32\WindowsPowerShell\v1.0'), (Join-Path $system 'System32\OpenSSH')
  ) -join ';'
  foreach ($folder in $env:TEMP, $env:RUNNER_TOOL_CACHE, $env:npm_config_cache, $env:npm_config_store_dir, $env:PNPM_HOME, $env:CARGO_TARGET_DIR) {
    New-Item -ItemType Directory -Force -Path $folder | Out-Null
  }

  $env:ACTIONS_RUNNER_INPUT_JITCONFIG = $config
  $config = $null
  try {
    $runner = Start-Process -FilePath $listener -ArgumentList 'run' -WorkingDirectory $Root -NoNewWindow -PassThru
    $null = $runner.Handle  # keeps the exit code readable after the process ends
  } finally {
    Remove-Item -LiteralPath Env:ACTIONS_RUNNER_INPUT_JITCONFIG -ErrorAction SilentlyContinue
  }
  Write-Output "win11 runner: started (pid $($runner.Id)); it takes one job and exits"
  if (-not $runner.WaitForExit($MaxMinutes * 60 * 1000)) {
    Write-Output "win11 runner: still running after $MaxMinutes minutes; stopping it"
    & taskkill.exe /F /T /PID $runner.Id | Out-Null
    Stop-Leftovers
    exit 124
  }
  $code = $runner.ExitCode
  Stop-Leftovers
  if ($null -eq $code) {
    Write-Output 'win11 runner: exited, but its exit code could not be read'
    exit 1
  }
  Write-Output "win11 runner: exited $code"
  exit $code
} finally {
  $mutex.ReleaseMutex()
  $mutex.Dispose()
}
