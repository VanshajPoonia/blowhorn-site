#!/usr/bin/env python3
"""Run build-windows.yml's win11 path: one build on the self-hosted west-win11 machine.

    make win11-runner-setup                                     once per runner version
    make win11-build REF=<product sha> VERSION=<X.Y.Z> [BRANCH=master] [TARGET=nsis]

`setup` copies win11/install-runner.ps1 to win11 and runs it: the pinned actions runner, its
SHA-256 checked, in W:\\blowhorn-site-runner. Nothing is registered.

`build` runs one win11-path build, in this order:

1. Preflight: no runner is registered on blowhorn-ai/blowhorn-site, and none runs on win11. Copies
   win11/run-once.ps1 and win11/job-started.ps1 into the runner folder.
2. Draws a one-time label, blowhorn-win11-<8 hex digits>, and dispatches build-windows.yml on the
   branch with runner=win11 and that label.
3. Finds the run and waits for its "Windows build on win11" job to queue for that label.
4. Refuses (and cancels the run) unless that job is the only waiting job a runner with that one
   label could take.
5. Asks GitHub for a just-in-time (JIT) runner config with that label alone; gh writes it into a
   pipe that then becomes the standard input of run-once.ps1 on win11 over ssh, so it never passes
   through this process, a file, a command line or a log. The runner takes the job, runs it and
   deregisters.
6. Checks the job ran on that runner, the runner is gone from the repository (deleting it if not)
   and no runner process is left on win11, waits for the run (the GitHub-hosted signing and smoke
   jobs) and prints each job's and step's time.

Needs gh logged in as an administrator of blowhorn-ai/blowhorn-site (the JIT config and the runner
list need it; with GITHUB_TOKEN and GH_TOKEN unset gh uses its keyring login), and `ssh win11`
reaching the win11 user whose profile is on W:. Exit 0 only when the run succeeded.
"""

from __future__ import annotations

import argparse
import json
import re
import secrets
import subprocess
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

REPO = "blowhorn-ai/blowhorn-site"
WORKFLOW = "build-windows.yml"
WIN11_JOB = "Windows build on win11"
LABEL_PREFIX = "blowhorn-win11-"
NAME_PREFIX = "west-win11-"
LABEL = re.compile(r"blowhorn-win11-[0-9a-f]{8}")
COMMIT = re.compile(r"[0-9a-f]{40}")
VERSION = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z.-]+)?")
RUN_URL = re.compile(rf"https://github\.com/{re.escape(REPO)}/actions/runs/(\d+)")
# The repository's own runners are all in group 1, Default.
DEFAULT_RUNNER_GROUP = 1
# Seconds gh may take to answer the JIT config request.
JIT_TIMEOUT = 60
HERE = Path(__file__).resolve().parent
WIN11_DIR = HERE / "win11"
DEFAULT_HOST = "win11"
DEFAULT_ROOT = "W:\\blowhorn-site-runner"
WAITING = ("queued", "waiting", "pending", "requested")
ACTIVE_RUNS = ("queued", "in_progress", "waiting", "pending", "requested")
# GitHub's clock against this one: a run created a little before the dispatch time still counts.
SKEW = timedelta(seconds=30)


class Win11Error(RuntimeError):
    """An error that may name the run to cancel, so a run found while waiting is not left queued."""

    def __init__(self, message: str, run_id: str | None = None):
        super().__init__(message)
        self.run_id = run_id


class NotFound(Win11Error):
    """A 404: a run's jobs are not listed for a few seconds after the dispatch creates it."""


def log(message: str) -> None:
    print(f"win11-build: {message}", flush=True)


def new_label(token: Callable[[int], str] = secrets.token_hex) -> tuple[str, str]:
    """A one-time runner label and the runner's name, sharing one random suffix."""
    suffix = token(4)
    return f"{LABEL_PREFIX}{suffix}", f"{NAME_PREFIX}{suffix}"


def run_name(version: str, ref: str) -> str:
    """build-windows.yml's run-name; publish-dmg.yml and the product's release read it back."""
    return f"Build Windows preview {version} {ref}"


def parse_time(stamp: str | None) -> datetime | None:
    return datetime.fromisoformat(stamp.replace("Z", "+00:00")) if stamp else None


def our_job(jobs: list[dict], label: str) -> dict | None:
    """The run's win11 job, when it asked for exactly this label."""
    found = [job for job in jobs if job.get("name") == WIN11_JOB and job.get("labels") == [label]]
    return found[0] if len(found) == 1 else None


def competing_jobs(waiting_jobs: list[dict], label: str, own_job_id: int) -> list[str]:
    """Waiting jobs other than ours that a runner holding only `label` could be handed."""
    return [
        f"{job.get('name')} ({job.get('html_url') or job.get('id')})"
        for job in waiting_jobs
        if job.get("id") != own_job_id and job.get("status") in WAITING and set(job.get("labels") or []) <= {label}
    ]


def durations(jobs: list[dict]) -> list[str]:
    """Each job's and step's wall time, as `<seconds>s <name>` lines."""
    lines = []
    for job in jobs:
        start, end = parse_time(job.get("started_at")), parse_time(job.get("completed_at"))
        took = f"{(end - start).total_seconds():.0f}s" if start and end else "-"
        lines.append(f"{took:>6} {job.get('name')} ({job.get('conclusion')}, {job.get('runner_name') or 'no runner'})")
        for step in job.get("steps") or []:
            s, e = parse_time(step.get("started_at")), parse_time(step.get("completed_at"))
            if s and e:
                lines.append(f"{(e - s).total_seconds():>8.0f}s   {step.get('name')} ({step.get('conclusion')})")
    return lines


@dataclass
class GitHub:
    """gh, as whoever is logged in. Never handed a JIT config: start_runner pipes that past this process."""

    run: Callable = subprocess.run

    def api(self, path: str, *args: str) -> dict:
        done = self.run(["gh", "api", *args, path], capture_output=True, text=True)
        if done.returncode != 0:
            kind = NotFound if "HTTP 404" in done.stderr else Win11Error
            raise kind(f"gh api {path} failed (exit {done.returncode}): {done.stderr.strip()[:300]}")
        return json.loads(done.stdout) if done.stdout.strip() else {}

    def runners(self) -> list[dict]:
        return self.api(f"repos/{REPO}/actions/runners?per_page=100").get("runners", [])

    def delete_runner(self, runner_id: int) -> None:
        self.api(f"repos/{REPO}/actions/runners/{runner_id}", "-X", "DELETE")

    def dispatch(self, branch: str, inputs: dict[str, str]) -> str | None:
        """Dispatch build-windows.yml; the run id when gh prints the run's URL."""
        fields = [arg for name, value in inputs.items() for arg in ("-f", f"{name}={value}")]
        done = self.run(["gh", "workflow", "run", WORKFLOW, "--repo", REPO, "--ref", branch, *fields], capture_output=True, text=True)
        if done.returncode != 0:
            raise Win11Error(f"gh workflow run {WORKFLOW} failed (exit {done.returncode}): {done.stderr.strip()[:300]}")
        match = RUN_URL.search(done.stdout + done.stderr)
        return match.group(1) if match else None

    def recent_runs(self, branch: str) -> list[dict]:
        return self.api(f"repos/{REPO}/actions/workflows/{WORKFLOW}/runs?event=workflow_dispatch&branch={branch}&per_page=20").get("workflow_runs", [])

    def run_info(self, run_id: str) -> dict:
        return self.api(f"repos/{REPO}/actions/runs/{run_id}")

    def jobs(self, run_id: str) -> list[dict]:
        return self.api(f"repos/{REPO}/actions/runs/{run_id}/jobs?filter=latest&per_page=100").get("jobs", [])

    def waiting_jobs(self) -> list[dict]:
        """Every job still waiting for a runner in this repository, from every active run."""
        found = []
        for status in ACTIVE_RUNS:
            listing = self.api(f"repos/{REPO}/actions/runs?status={status}&per_page=100")
            if listing.get("total_count", 0) > 100:
                raise Win11Error(f"more than 100 {status} runs; cannot check that none could take this runner")
            for run in listing.get("workflow_runs", []):
                found.extend(job for job in self.jobs(str(run["id"])) if job.get("status") in WAITING)
        return found

    def cancel(self, run_id: str) -> None:
        done = self.run(["gh", "run", "cancel", run_id, "--repo", REPO], capture_output=True, text=True)
        if done.returncode != 0:
            raise Win11Error(f"gh run cancel {run_id} failed (exit {done.returncode}): {done.stderr.strip()[:300]}")


@dataclass
class Win11:
    """ssh and scp to the win11 user. PowerShell scripts arrive on stdin or as copied files, never inline."""

    host: str = DEFAULT_HOST
    root: str = DEFAULT_ROOT
    run: Callable = subprocess.run

    def powershell(self, script: str) -> subprocess.CompletedProcess:
        return self.run(
            ["ssh", self.host, "powershell -NoProfile -NonInteractive -ExecutionPolicy Bypass -Command -"],
            input=script,
            capture_output=True,
            text=True,
        )

    def copy(self, files: list[Path]) -> None:
        remote = self.root.replace("\\", "/") + "/"
        done = self.run(["scp", "-q", *map(str, files), f"{self.host}:{remote}"], capture_output=True, text=True)
        if done.returncode != 0:
            raise Win11Error(f"copying {', '.join(f.name for f in files)} to {self.host}:{self.root} failed: {done.stderr.strip()[:300]}")

    def file_command(self, script: str, *args: str) -> str:
        return " ".join(["powershell -NoProfile -NonInteractive -ExecutionPolicy Bypass -File", f"{self.root}\\{script}", "-Root", self.root, *args])

    def runner_processes(self) -> list[str]:
        done = self.powershell(
            "Get-Process -Name Runner.Listener, Runner.Worker -ErrorAction SilentlyContinue | "
            f"Where-Object {{ $_.Path -like '{self.root}\\*' }} | ForEach-Object {{ '{{0}} {{1}}' -f $_.ProcessName, $_.Id }}\n"
            # Get-Process with no match leaves $? false, which -Command - would turn into exit 1.
            "exit 0\n"
        )
        if done.returncode != 0:
            raise Win11Error(f"could not list runner processes on {self.host} (exit {done.returncode})")
        return [line for line in done.stdout.splitlines() if line.strip()]


def start_runner(label: str, name: str, win11: Win11, popen: Callable = subprocess.Popen) -> int:
    """Generate the JIT config and hand it to run-once.ps1 on win11; returns when the runner exits.

    gh writes the config into a pipe and exits; only then does ssh start, with that pipe as its
    standard input. The config sits in the kernel's pipe buffer in between (a few KB, well under it):
    never in this process, a file or any command line. ssh starts last because Windows PowerShell
    5.1 under Windows' OpenSSH server hangs reading a standard input whose data arrives after it
    starts, and gh takes a second to answer; with the data already waiting it reads it at once."""
    jit = popen(
        [
            "gh", "api", "-X", "POST", f"repos/{REPO}/actions/runners/generate-jitconfig",
            "-f", f"name={name}", "-F", f"runner_group_id={DEFAULT_RUNNER_GROUP}",
            "-f", f"labels[]={label}", "-f", "work_folder=_work",
            "--jq", ".encoded_jit_config",
        ],
        stdout=subprocess.PIPE,
    )
    try:
        code = jit.wait(timeout=JIT_TIMEOUT)
    except subprocess.TimeoutExpired:
        jit.kill()
        jit.wait()
        jit.stdout.close()
        raise Win11Error(f"gh did not answer the JIT runner request within {JIT_TIMEOUT} seconds") from None
    if code != 0:
        jit.stdout.close()
        raise Win11Error(f"gh could not generate a JIT runner config (exit {code}); is gh logged in as a repository administrator?")
    runner = popen(["ssh", win11.host, win11.file_command("run-once.ps1")], stdin=jit.stdout)
    jit.stdout.close()
    return runner.wait()


def wait_for_job(gh: GitHub, run_id: str | None, branch: str, version: str, ref: str, label: str, since: datetime, timeout: float) -> tuple[str, dict]:
    """The run and its win11 job, once that job waits for a runner with `label`."""
    deadline = time.monotonic() + timeout
    title = run_name(version, ref)
    seen: str | None = run_id
    while True:
        candidates = [run_id] if run_id else [
            str(run["id"])
            for run in gh.recent_runs(branch)
            if run.get("display_title") == title and (parse_time(run.get("created_at")) or since) >= since
        ]
        for candidate in candidates:
            seen = candidate
            try:
                job = our_job(gh.jobs(candidate), label)
            except NotFound:
                continue
            except Win11Error as error:
                raise Win11Error(str(error), run_id=candidate) from error
            if job and job.get("status") in WAITING:
                return candidate, job
            if job:
                raise Win11Error(f"the win11 job of run {candidate} is {job.get('status')} before its runner was started", run_id=candidate)
        if time.monotonic() > deadline:
            raise Win11Error(f"no '{WIN11_JOB}' job waiting for {label} within {timeout / 60:.0f} minutes", run_id=seen)
        time.sleep(10)


def wait_for_run(gh: GitHub, run_id: str, timeout: float) -> dict:
    deadline = time.monotonic() + timeout
    while True:
        info = gh.run_info(run_id)
        if info.get("status") == "completed":
            return info
        if time.monotonic() > deadline:
            raise Win11Error(f"run {run_id} did not complete within {timeout / 60:.0f} minutes")
        time.sleep(30)


def ensure_deregistered(gh: GitHub, name: str, tries: int = 12) -> bool:
    """True when the runner left by itself; otherwise it is deleted here and False is returned."""
    for _ in range(tries):
        if not [runner for runner in gh.runners() if runner.get("name") == name]:
            return True
        time.sleep(5)
    for runner in gh.runners():
        if runner.get("name") == name:
            gh.delete_runner(runner["id"])
    return False


def setup(win11: Win11) -> int:
    done = win11.powershell(f"New-Item -ItemType Directory -Force -Path '{win11.root}' | Out-Null\n")
    if done.returncode != 0:
        raise Win11Error(f"could not create {win11.root} on {win11.host}")
    win11.copy([WIN11_DIR / "install-runner.ps1"])
    return subprocess.run(["ssh", win11.host, win11.file_command("install-runner.ps1")]).returncode


def build(args: argparse.Namespace, gh: GitHub, win11: Win11) -> int:
    if not COMMIT.fullmatch(args.ref):
        raise Win11Error("REF must be a full 40-character product commit")
    if not VERSION.fullmatch(args.version):
        raise Win11Error("VERSION must be X.Y.Z")
    registered = gh.runners()
    if registered:
        raise Win11Error(f"runners are already registered on {REPO} ({', '.join(r.get('name', '?') for r in registered)}); one win11 build at a time")
    if leftovers := win11.runner_processes():
        raise Win11Error(f"a runner is still running on {win11.host}: {', '.join(leftovers)}")
    win11.copy([WIN11_DIR / "run-once.ps1", WIN11_DIR / "job-started.ps1"])

    label, name = new_label()
    since = datetime.now(timezone.utc).replace(microsecond=0) - SKEW
    inputs = {"ref": args.ref, "version": args.version, "target": args.target, "runner": "win11", "win11_label": label}
    run_id = gh.dispatch(args.branch, inputs)
    log(f"dispatched {WORKFLOW} on {args.branch} for {args.version} {args.ref} with label {label}")
    started = False
    leftover_processes: list[str] = []
    try:
        run_id, job = wait_for_job(gh, run_id, args.branch, args.version, args.ref, label, since, args.queue_minutes * 60)
        log(f"run https://github.com/{REPO}/actions/runs/{run_id}: '{WIN11_JOB}' waits for {label}")
        if competing := competing_jobs(gh.waiting_jobs(), label, job["id"]):
            raise Win11Error(f"other waiting jobs could take a runner labelled {label}: {'; '.join(competing)}")
        log(f"starting JIT runner {name} on {win11.host}")
        started = True
        code = start_runner(label, name, win11)
        log(f"the win11 runner exited {code}")
        ran = our_job(gh.jobs(run_id), label) or {}
        if ran.get("runner_name") != name:
            raise Win11Error(f"the win11 job ran on {ran.get('runner_name')!r}, not {name}")
    except BaseException as error:
        # A run found while waiting rides on the error: dispatch printed no URL, so run_id is still unset.
        if cancel_id := getattr(error, "run_id", None) or run_id:
            cancel_if_waiting(gh, cancel_id, label)
        raise
    finally:
        if started:
            left = ensure_deregistered(gh, name)
            log("runner deregistered itself" if left else f"runner {name} was still registered; deleted it")
            leftover_processes = win11.runner_processes()
            log("no runner process left on win11" if not leftover_processes else f"runner processes left on win11: {', '.join(leftover_processes)}")

    info = wait_for_run(gh, run_id, args.run_minutes * 60)
    for line in durations(gh.jobs(run_id)):
        print(line)
    log(f"run https://github.com/{REPO}/actions/runs/{run_id} concluded {info.get('conclusion')}")
    if leftover_processes:
        raise Win11Error(f"runner processes left on win11: {', '.join(leftover_processes)}")
    return 0 if info.get("conclusion") == "success" else 1


def cancel_if_waiting(gh: GitHub, run_id: str, label: str) -> None:
    """Cancel the run when its win11 job never got a runner, so it does not wait a day for one."""
    try:
        try:
            job = our_job(gh.jobs(run_id), label)
        except Win11Error:
            job = None  # unreadable: cancel rather than leave a job waiting a day for a runner
        if job is None or job.get("status") in WAITING:
            gh.cancel(run_id)
            log(f"cancelled run {run_id}: its win11 job never ran")
    except Win11Error as error:
        log(f"could not cancel run {run_id}: {error}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--host", default=DEFAULT_HOST, help="ssh host of the win11 machine")
    parser.add_argument("--root", default=DEFAULT_ROOT, help="the runner folder on win11 (on W:)")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("setup", help="install the pinned actions runner on win11")
    one = sub.add_parser("build", help="one build-windows.yml run on the win11 path")
    one.add_argument("--ref", required=True, help="product commit (40 hex digits)")
    one.add_argument("--version", required=True, help="desktop version, X.Y.Z")
    one.add_argument("--branch", default="master", help="blowhorn-site branch to dispatch on (signing runs only on master)")
    one.add_argument("--target", default="nsis", choices=("nsis", "appx"))
    one.add_argument("--queue-minutes", type=float, default=40, help="how long to wait for the win11 job to queue")
    one.add_argument("--run-minutes", type=float, default=90, help="how long to wait for the whole run")
    args = parser.parse_args(argv)
    win11 = Win11(host=args.host, root=args.root)
    try:
        return setup(win11) if args.command == "setup" else build(args, GitHub(), win11)
    except Win11Error as error:
        log(f"error: {error}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
