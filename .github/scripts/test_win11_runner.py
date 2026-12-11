#!/usr/bin/env python3
"""build-windows/win11_runner.py (make win11-build) and the win11 PowerShell scripts it runs.

The flow is driven with a stub gh and stub ssh; nothing here talks to GitHub or win11. The
PowerShell scripts run only on win11, so their rules are read from the files: the JIT config
arrives on stdin and leaves the environment once the runner starts, caches stay on W:, no signing
variable reaches the job, and the job-started hook admits only this workflow's dispatch."""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE / "build-windows"))
import win11_runner as w  # noqa: E402

REF = "1ab726a56bbc9ff82e89f5b9340a1b4fd123a00d"
LABEL = "blowhorn-win11-0a1b2c3d"
NAME = "west-win11-0a1b2c3d"
WIN11 = HERE / "build-windows" / "win11"


def job(job_id=1, name=w.WIN11_JOB, labels=(LABEL,), status="queued", runner_name=None, **extra):
    return {"id": job_id, "name": name, "labels": list(labels), "status": status, "runner_name": runner_name, **extra}


class PureTest(unittest.TestCase):
    def test_label_and_name_share_one_random_suffix(self):
        label, name = w.new_label()
        self.assertRegex(label, w.LABEL)
        self.assertEqual(label.removeprefix(w.LABEL_PREFIX), name.removeprefix(w.NAME_PREFIX))
        self.assertNotEqual(w.new_label()[0], label)
        self.assertEqual(w.new_label(lambda n: "0a1b2c3d"), (LABEL, NAME))

    def test_the_run_name_is_the_one_publish_dmg_reads(self):
        self.assertEqual(w.run_name("3.0.5", REF), f"Build Windows preview 3.0.5 {REF}")

    def test_our_job_is_the_win11_job_asking_for_exactly_this_label(self):
        self.assertEqual(w.our_job([job(name="Windows build", labels=["windows-latest"]), job(7)], LABEL)["id"], 7)
        self.assertIsNone(w.our_job([job(labels=[LABEL, "self-hosted"])], LABEL))
        self.assertIsNone(w.our_job([job(labels=["blowhorn-win11-ffffffff"])], LABEL))

    def test_a_waiting_job_a_runner_with_only_this_label_could_take_competes(self):
        waiting = [
            job(1),
            job(2, name="evil", html_url="https://x/2"),
            job(3, name="hosted", labels=["ubuntu-latest"]),
            job(4, name="two labels", labels=[LABEL, "self-hosted"]),
            job(5, name="done", status="completed"),
            job(6, name="no label", labels=[]),
        ]
        self.assertEqual(w.competing_jobs(waiting, LABEL, 1), ["evil (https://x/2)", "no label (6)"])

    def test_durations_list_each_job_and_step(self):
        lines = w.durations([
            {
                "name": "Windows build on win11", "conclusion": "success", "runner_name": NAME,
                "started_at": "2026-12-07T20:00:00Z", "completed_at": "2026-12-07T20:08:20Z",
                "steps": [{"name": "Set up job", "conclusion": "success", "started_at": "2026-12-07T20:00:00Z", "completed_at": "2026-12-07T20:00:02Z"}],
            }
        ])
        self.assertEqual(lines, [f"  500s Windows build on win11 (success, {NAME})", "       2s   Set up job (success)"])


class StartRunnerTest(unittest.TestCase):
    def proc_class(self, calls, gh_code=0):
        class Proc:
            def __init__(self, argv, stdin=None, stdout=None):
                calls.append({"argv": argv, "stdin": stdin, "stdout": stdout, "proc": self})
                self.argv = argv
                self.stdout = mock.Mock() if stdout is subprocess.PIPE else None
                self.waited = False

            def wait(self, timeout=None):
                self.waited = True
                return gh_code if self.argv[0] == "gh" else 0

        return Proc

    def test_the_jit_config_goes_from_gh_s_stdout_to_ssh_s_stdin_and_never_onto_a_command_line(self):
        calls = []
        self.assertEqual(w.start_runner(LABEL, NAME, w.Win11(), popen=self.proc_class(calls)), 0)
        gh, ssh = calls
        self.assertEqual(gh["argv"][:5], ["gh", "api", "-X", "POST", f"repos/{w.REPO}/actions/runners/generate-jitconfig"])
        self.assertEqual(gh["argv"][-2:], ["--jq", ".encoded_jit_config"])
        self.assertIn(f"labels[]={LABEL}", gh["argv"])
        self.assertIn("runner_group_id=1", gh["argv"])
        self.assertIs(gh["stdout"], subprocess.PIPE)
        self.assertEqual(ssh["argv"][:2], ["ssh", "win11"])
        self.assertEqual(ssh["argv"][2], r"powershell -NoProfile -NonInteractive -ExecutionPolicy Bypass -File W:\blowhorn-site-runner\run-once.ps1 -Root W:\blowhorn-site-runner")
        self.assertIs(ssh["stdin"], gh["proc"].stdout)
        self.assertNotIn("jitconfig", " ".join(ssh["argv"]).lower())
        gh["proc"].stdout.read.assert_not_called()
        gh["proc"].stdout.close.assert_called_once()

    def test_ssh_starts_only_after_gh_has_answered(self):
        calls = []
        w.start_runner(LABEL, NAME, w.Win11(), popen=self.proc_class(calls))
        # Windows PowerShell 5.1 under OpenSSH hangs on stdin data that arrives after it starts.
        self.assertTrue(calls[0]["proc"].waited)

    def test_a_refused_jit_request_never_reaches_win11(self):
        calls = []
        with self.assertRaisesRegex(w.Win11Error, "JIT runner config"):
            w.start_runner(LABEL, NAME, w.Win11(), popen=self.proc_class(calls, gh_code=1))
        self.assertEqual([call["argv"][0] for call in calls], ["gh"])


class FakeGitHub:
    def __init__(self, jobs_after_runner=None, runners_after=()):
        self.runner_list = []
        self.runners_after = list(runners_after)
        self.dispatched = None
        self.cancelled = []
        self.jit_started = False
        self.jobs_after_runner = jobs_after_runner or [job(status="completed", runner_name=NAME, conclusion="success")]
        self.deleted = []

    def runners(self):
        return self.runners_after.pop(0) if self.jit_started and self.runners_after else ([] if self.jit_started else self.runner_list)

    def delete_runner(self, runner_id):
        self.deleted.append(runner_id)

    def dispatch(self, branch, inputs):
        self.dispatched = (branch, inputs)
        return "555"

    def jobs(self, run_id):
        return self.jobs_after_runner if self.jit_started else [job()]

    def waiting_jobs(self):
        return [job()]

    def run_info(self, run_id):
        return {"status": "completed", "conclusion": "success"}

    def cancel(self, run_id):
        self.cancelled.append(run_id)


class FakeWin11(w.Win11):
    def __init__(self):
        super().__init__()
        self.copied = []

    def runner_processes(self):
        return []

    def copy(self, files):
        self.copied.extend(f.name for f in files)


def args(**changes):
    base = {"ref": REF, "version": "3.0.5", "branch": "master", "target": "nsis", "queue_minutes": 1, "run_minutes": 1}
    base.update(changes)
    return argparse.Namespace(**base)


class BuildFlowTest(unittest.TestCase):
    def run_build(self, gh, start=None, **changes):
        def default_start(label, name, win11):
            gh.jit_started = True
            return 0

        with mock.patch.object(w, "new_label", return_value=(LABEL, NAME)), mock.patch.object(w, "start_runner", start or default_start), mock.patch.object(w.time, "sleep"):
            return w.build(args(**changes), gh, FakeWin11())

    def test_a_win11_build_dispatches_with_its_label_runs_one_runner_and_waits_for_the_run(self):
        gh = FakeGitHub()
        self.assertEqual(self.run_build(gh), 0)
        self.assertEqual(gh.dispatched, ("master", {"ref": REF, "version": "3.0.5", "target": "nsis", "runner": "win11", "win11_label": LABEL}))
        self.assertEqual(gh.cancelled, [])
        self.assertEqual(gh.deleted, [])

    def test_bad_inputs_or_a_registered_runner_stop_before_any_dispatch(self):
        for changes in ({"ref": "abc"}, {"version": "v3.0.5"}):
            gh = FakeGitHub()
            with self.subTest(changes=changes), self.assertRaises(w.Win11Error):
                self.run_build(gh, **changes)
            self.assertIsNone(gh.dispatched)
        gh = FakeGitHub()
        gh.runner_list = [{"id": 3, "name": "west-win11-ffffffff"}]
        with self.assertRaisesRegex(w.Win11Error, "already registered"):
            self.run_build(gh)
        self.assertIsNone(gh.dispatched)

    def test_a_competing_waiting_job_cancels_the_run_and_starts_no_runner(self):
        gh = FakeGitHub()
        gh.waiting_jobs = lambda: [job(), job(9, name="pr job")]
        started = []
        with self.assertRaisesRegex(w.Win11Error, "other waiting jobs"):
            self.run_build(gh, start=lambda *a: started.append(a))
        self.assertEqual(started, [])
        self.assertEqual(gh.cancelled, ["555"])

    def test_a_runner_that_never_took_the_job_cancels_the_run(self):
        gh = FakeGitHub(jobs_after_runner=[job(status="queued")])
        with self.assertRaisesRegex(w.Win11Error, "ran on None"):
            self.run_build(gh)
        self.assertEqual(gh.cancelled, ["555"])

    def test_a_runner_still_registered_after_its_job_is_deleted(self):
        gh = FakeGitHub(runners_after=[[{"id": 42, "name": NAME}]] * 20)
        self.assertEqual(self.run_build(gh), 0)
        self.assertEqual(gh.deleted, [42])

    def test_a_run_whose_jobs_are_not_listed_yet_is_asked_again(self):
        gh = FakeGitHub()
        answers = [w.NotFound("gh api .../jobs failed: HTTP 404")]
        real = gh.jobs

        def jobs(run_id):
            if answers:
                raise answers.pop()
            return real(run_id)

        gh.jobs = jobs
        self.assertEqual(self.run_build(gh), 0)

    def test_an_error_before_the_runner_cancels_the_run_even_when_its_jobs_cannot_be_read(self):
        gh = FakeGitHub()
        listings = [[job()]]

        def jobs(run_id):
            if listings:
                return listings.pop()
            raise w.Win11Error("unreadable")

        def waiting_jobs():
            raise w.Win11Error("boom")

        gh.jobs, gh.waiting_jobs = jobs, waiting_jobs
        with self.assertRaisesRegex(w.Win11Error, "boom"):
            self.run_build(gh)
        self.assertEqual(gh.cancelled, ["555"])

    def test_a_run_found_while_waiting_is_cancelled_when_the_wait_times_out_or_its_jobs_cannot_be_read(self):
        # dispatch printed no run URL, so the run is only known from the listing of recent runs.
        title = w.run_name("3.0.5", REF)
        recent = [{"id": 777, "display_title": title, "created_at": "2999-01-01T00:00:00Z"}]
        for name, jobs, message in (
            ("timeout", lambda run_id: [], "waiting for"),
            ("unreadable", lambda run_id: (_ for _ in ()).throw(w.Win11Error("api down")), "api down"),
        ):
            with self.subTest(name):
                gh = FakeGitHub()
                gh.dispatch = lambda branch, inputs: None
                gh.recent_runs = lambda branch: recent
                gh.jobs = jobs
                clock = iter(range(0, 10_000, 100))
                with mock.patch.object(w.time, "monotonic", lambda: next(clock)), self.assertRaisesRegex(w.Win11Error, message):
                    self.run_build(gh)
                self.assertEqual(gh.cancelled, ["777"])

    def test_a_runner_process_left_on_win11_fails_a_build_whose_run_succeeded(self):
        gh = FakeGitHub()
        answers = iter([[], ["Runner.Worker (pid 4)"]])  # clean at the preflight, a worker left after the run
        with mock.patch.object(FakeWin11, "runner_processes", lambda self: next(answers)):
            with self.assertRaisesRegex(w.Win11Error, r"left on win11: Runner\.Worker"):
                self.run_build(gh)
        self.assertEqual(gh.cancelled, [])

    def test_a_failed_run_exits_nonzero(self):
        gh = FakeGitHub()
        gh.run_info = lambda run_id: {"status": "completed", "conclusion": "failure"}
        self.assertEqual(self.run_build(gh), 1)


class PowerShellScriptsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.run_once = (WIN11 / "run-once.ps1").read_text()
        cls.hook = (WIN11 / "job-started.ps1").read_text()
        cls.install = (WIN11 / "install-runner.ps1").read_text()

    def test_the_jit_config_is_read_from_stdin_into_the_environment_and_dropped_once_the_runner_starts(self):
        text = self.run_once
        self.assertIn("$config = [Console]::In.ReadToEnd().Trim()", text)
        self.assertIn("$env:ACTIONS_RUNNER_INPUT_JITCONFIG = $config", text)
        start = text.index("Start-Process -FilePath $listener -ArgumentList 'run'")
        self.assertLess(text.index("$env:ACTIONS_RUNNER_INPUT_JITCONFIG = $config"), start)
        self.assertIn("Remove-Item -LiteralPath Env:ACTIONS_RUNNER_INPUT_JITCONFIG", text[start:])
        body = text[text.index("#>") + 2 :]
        code = "\n".join(line for line in body.splitlines() if not line.lstrip().startswith("#"))
        self.assertNotIn("--jitconfig", code)
        # The config is never written, logged or echoed.
        for writer in ("Out-File", "Set-Content", "Add-Content", "Write-Host $config", "Write-Output $config", "Tee-Object"):
            self.assertNotIn(writer, code)
        # Read, checked for shape, handed to the runner's environment and dropped: nothing else touches it.
        self.assertEqual(
            [line.strip() for line in code.splitlines() if "$config" in line],
            [
                "$config = [Console]::In.ReadToEnd().Trim()",
                "if ($config.Length -lt 100 -or $config -notmatch '^[A-Za-z0-9+/=]+$') {",
                "$env:ACTIONS_RUNNER_INPUT_JITCONFIG = $config",
                "$config = $null",
            ],
        )

    def test_the_job_s_caches_and_temp_are_on_w_and_no_signing_variable_reaches_it(self):
        text = self.run_once
        for name in ("TEMP", "TMP", "RUNNER_TOOL_CACHE", "AGENT_TOOLSDIRECTORY", "npm_config_cache", "npm_config_store_dir", "PNPM_HOME", "CARGO_TARGET_DIR"):
            self.assertRegex(text, rf"\$env:{name} = 'W:\\")
        for name in ("CARGO_HOME", "RUSTUP_HOME", "ELECTRON_BUILDER_CACHE", "electron_config_cache"):
            self.assertRegex(text, rf"\$env:{name} = Join-Path \$profileDir ")
        self.assertIn("$profileDir.StartsWith('W:\\'", text)
        self.assertIn("$Root.StartsWith('W:\\'", text)
        removed = re.search(r"foreach \(\$name in ([^)]*)\) \{\s*Remove-Item -LiteralPath \"Env:\$name\"", text)
        self.assertIsNotNone(removed)
        for name in ("CSC_LINK", "CSC_KEY_PASSWORD", "WIN_CSC_LINK", "WIN_CSC_KEY_PASSWORD", "GH_TOKEN", "GITHUB_TOKEN"):
            self.assertIn(f"'{name}'", removed.group(1))
        self.assertIn("$env:CSC_IDENTITY_AUTO_DISCOVERY = 'false'", text)
        self.assertIn("$env:ACTIONS_RUNNER_HOOK_JOB_STARTED = $hook", text)

    def test_the_hook_admits_only_this_workflow_s_dispatch_of_the_win11_job(self):
        text = self.hook
        self.assertIn("$env:GITHUB_EVENT_NAME -ceq 'workflow_dispatch'", text)
        self.assertIn("$env:GITHUB_REPOSITORY -ceq 'blowhorn-ai/blowhorn-site'", text)
        self.assertIn("$env:GITHUB_WORKFLOW_REF -clike 'blowhorn-ai/blowhorn-site/.github/workflows/build-windows.yml@refs/heads/*'", text)
        self.assertIn("$env:GITHUB_JOB -ceq 'build-windows-win11'", text)
        self.assertIn("exit 1", text)

    def test_a_refused_job_has_the_worker_stopped_so_no_unconditional_step_runs_after_it(self):
        text = self.hook
        refused = text[text.index("if ($failed.Count -gt 0) {") :]
        self.assertLess(refused.index("taskkill.exe /F /T"), refused.index("exit 1"))
        self.assertIn("Runner.Worker", refused)

    def test_one_build_at_a_time_through_a_machine_wide_mutex_held_until_cleanup(self):
        text = self.run_once
        mutex = text.index("Global\\BlowhornWin11Runner")
        self.assertLess(mutex, text.index("Runner.Listener -ErrorAction SilentlyContinue | Where-Object { $_.Path -like \"$Root\\*\" }).Count -gt 0"))
        # Every cleanup, the one after the runner exits included, runs before the mutex is released.
        self.assertGreater(text.index("$mutex.ReleaseMutex()"), text.rindex("Stop-Leftovers"))
        self.assertIn("catch [System.Threading.AbandonedMutexException]", text)

    def test_the_runner_download_is_pinned_and_checked(self):
        version = re.search(r"\$Version = '([0-9.]+)'", self.install)
        digest = re.search(r"\$Sha256 = '([0-9a-f]{64})'", self.install)
        self.assertIsNotNone(version)
        self.assertIsNotNone(digest)
        self.assertIn("Get-FileHash -Algorithm SHA256", self.install)
        self.assertIn("if ($actual -ne $Sha256)", self.install)
        self.assertIn("$Root.StartsWith('W:\\'", self.install)


if __name__ == "__main__":
    unittest.main()
