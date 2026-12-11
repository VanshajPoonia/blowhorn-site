<#
The win11 runner's job-started hook (ACTIONS_RUNNER_HOOK_JOB_STARTED, set by run-once.ps1). The
runner runs it before any step of every job it takes; a nonzero exit fails the job and skips every step
with a default condition. A step with an unconditional condition (if: always(), failure() or
!cancelled()) would still run after a nonzero exit, so a refused job also has the runner's worker
process tree stopped here, and this job must never gain such a step.

It accepts only what build-windows.yml's win11 path sends: a workflow_dispatch (which needs write
access to the repository) of blowhorn-ai/blowhorn-site's build-windows.yml from one of its
branches, job build-windows-win11. Anything else, such as a pull request workflow from a fork that
somehow asked for this run's one-time label, is refused before it runs a line on win11.
#>
$checks = [ordered]@{
  repository = $env:GITHUB_REPOSITORY -ceq 'blowhorn-ai/blowhorn-site'
  event = $env:GITHUB_EVENT_NAME -ceq 'workflow_dispatch'
  workflow = $env:GITHUB_WORKFLOW_REF -clike 'blowhorn-ai/blowhorn-site/.github/workflows/build-windows.yml@refs/heads/*'
  job = $env:GITHUB_JOB -ceq 'build-windows-win11'
}
$failed = @($checks.Keys | Where-Object { -not $checks[$_] })
if ($failed.Count -gt 0) {
  Write-Output "win11 runner: refused this job: $($failed -join ', ') not as build-windows.yml's win11 path sends it (event $env:GITHUB_EVENT_NAME, job $env:GITHUB_JOB)"
  # Fail closed: end the worker (this hook's ancestor) and everything under it, so no later step runs.
  foreach ($worker in @(Get-Process -Name Runner.Worker -ErrorAction SilentlyContinue)) {
    & taskkill.exe /F /T /PID $worker.Id | Out-Null
  }
  exit 1
}
Write-Output 'win11 runner: job accepted (workflow_dispatch of build-windows.yml, job build-windows-win11)'
exit 0
