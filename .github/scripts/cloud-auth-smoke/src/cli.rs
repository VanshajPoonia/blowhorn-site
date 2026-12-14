// SPDX-License-Identifier: AGPL-3.0-only
//! The shipped CLI: every run gets its own throwaway config dir and no Keychain.

use std::ffi::OsString;
use std::fs::{self, DirBuilder};
use std::io::{BufRead, BufReader, ErrorKind, Read};
use std::os::unix::fs::DirBuilderExt;
use std::os::unix::process::ExitStatusExt;
use std::path::{Path, PathBuf};
use std::process::{Child, Command, ExitStatus, Stdio};
use std::sync::mpsc;
use std::sync::{Arc, Mutex, MutexGuard, PoisonError};
use std::thread;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use serde_json::{Map, Value};

use crate::{Failure, Res, fail};

/// How often a wait checks whether the CLI exited.
const POLL: Duration = Duration::from_millis(100);
/// How long to wait for a pipe's last bytes once the CLI exited (a grandchild may hold it open).
const DRAIN: Duration = Duration::from_secs(5);
/// How long `auth login` may take to print its authorize URL.
const AUTHORIZE_WAIT: Duration = Duration::from_secs(60);

pub struct Cli {
    engine: PathBuf,
    pub dir: PathBuf,
    env: Vec<(OsString, OsString)>,
}

/// A running `auth login` that printed its authorize URL.
pub struct Login {
    child: Child,
    pub url: String,
    lines: Arc<Mutex<Vec<String>>>,
    stdout_done: mpsc::Receiver<()>,
}

/// The CLI's environment: this process's, minus the smoke secrets and any Cloud or Keychain setting.
pub fn child_env(
    vars: impl Iterator<Item = (OsString, OsString)>,
    dir: &Path,
    cloud: Option<&str>,
) -> Vec<(OsString, OsString)> {
    let mut env: Vec<(OsString, OsString)> = vars
        .filter(|(k, _)| {
            let k = k.to_string_lossy();
            !(k.starts_with("BLOWHORN_SMOKE_")
                || k.starts_with("BLOWHORN_CLOUD_")
                || k == "BLOWHORN_KEYCHAIN"
                || k == "BLOWHORN_RUN_SOURCE")
        })
        .collect();
    env.push((
        "BLOWHORN_CLOUD_CONFIG_DIR".into(),
        dir.as_os_str().to_owned(),
    ));
    env.push(("BLOWHORN_KEYCHAIN".into(), "0".into()));
    env.push(("BLOWHORN_RUN_SOURCE".into(), "smoke".into()));
    if let Some(cloud) = cloud.filter(|c| !c.is_empty()) {
        env.push(("BLOWHORN_CLOUD_API_BASE".into(), cloud.into()));
    }
    env
}

/// A new private (0700) directory under the system temp dir.
fn throwaway_dir() -> Res<PathBuf> {
    let nanos = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map_or(0, |d| d.subsec_nanos());
    for n in 0..100 {
        let dir =
            std::env::temp_dir().join(format!("bh-auth-smoke-{}-{nanos}-{n}", std::process::id()));
        match DirBuilder::new().mode(0o700).create(&dir) {
            Ok(()) => return Ok(dir),
            Err(e) if e.kind() == ErrorKind::AlreadyExists => continue,
            Err(e) => return fail(format!("could not make a throwaway config dir: {e}")),
        }
    }
    fail("could not make a throwaway config dir: every name was taken")
}

fn lock<T>(m: &Mutex<T>) -> MutexGuard<'_, T> {
    m.lock().unwrap_or_else(PoisonError::into_inner)
}

/// The exit code as Python's returncode gives it: minus the signal for a killed process.
fn exit_code(status: ExitStatus) -> i32 {
    status
        .code()
        .or_else(|| status.signal().map(|s| -s))
        .unwrap_or(-1)
}

/// Kill the child unless it already exited, then reap it.
fn stop(child: &mut Child) -> Option<ExitStatus> {
    if let Ok(Some(status)) = child.try_wait() {
        return Some(status);
    }
    // The child may exit between the check and the kill; that kill error means nothing.
    let _ = child.kill();
    child.wait().ok()
}

/// The last `n` characters of `s`, without trailing whitespace.
fn tail(s: &str, n: usize) -> String {
    let mut last: Vec<char> = s.trim_end().chars().rev().take(n).collect();
    last.reverse();
    last.into_iter().collect()
}

/// Read a pipe to its end on a thread; the receiver gets everything it said.
fn drain(pipe: Option<impl Read + Send + 'static>) -> mpsc::Receiver<String> {
    let (tx, rx) = mpsc::channel();
    thread::spawn(move || {
        let mut bytes = Vec::new();
        if let Some(mut pipe) = pipe {
            // A read error ends the output; what came before it is kept.
            let _ = pipe.read_to_end(&mut bytes);
        }
        // The receiver is gone after a timeout or a login that went fine; then nobody needs this.
        let _ = tx.send(String::from_utf8_lossy(&bytes).into_owned());
    });
    rx
}

/// Run `cmd` to its exit within `timeout`. Returns its exit code, stdout and stderr.
fn capture(mut cmd: Command, timeout: Duration, what: &str) -> Res<(i32, String, String)> {
    let mut child = cmd
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .map_err(|e| Failure(format!("could not start `{what}`: {e}")))?;
    let (out, err) = (drain(child.stdout.take()), drain(child.stderr.take()));
    let deadline = Instant::now() + timeout;
    let code = loop {
        match child.try_wait() {
            Ok(Some(status)) => break exit_code(status),
            Ok(None) if Instant::now() < deadline => thread::sleep(POLL),
            Ok(None) => {
                stop(&mut child);
                return fail(format!(
                    "`{what}` did not exit within {} s",
                    timeout.as_secs_f64()
                ));
            }
            Err(e) => {
                stop(&mut child);
                return fail(format!("could not wait for `{what}`: {e}"));
            }
        }
    };
    let (out, err) = (
        out.recv_timeout(DRAIN).unwrap_or_default(),
        err.recv_timeout(DRAIN).unwrap_or_default(),
    );
    Ok((code, out, err))
}

/// The authorize URL from the first line `auth login --json` prints.
fn authorize_url(line: &str) -> Option<String> {
    let event: Value = serde_json::from_str(line.trim()).ok()?;
    if event.get("event")?.as_str()? != "authorize" {
        return None;
    }
    event
        .get("authorize_url")?
        .as_str()
        .filter(|u| !u.is_empty())
        .map(str::to_owned)
}

impl Cli {
    pub fn new(engine: &Path, cloud: Option<&str>) -> Res<Cli> {
        let dir = throwaway_dir()?;
        let env = child_env(std::env::vars_os(), &dir, cloud);
        Ok(Cli {
            engine: engine.to_path_buf(),
            dir,
            env,
        })
    }

    /// bin/python engine/blowhorn.py for a 2.x engine, bin/blowhorn for 3.0.
    pub fn argv(&self, args: &[&str]) -> Vec<OsString> {
        let python = self.engine.join("bin").join("python");
        let mut argv: Vec<OsString> = if python.exists() {
            vec![
                python.into_os_string(),
                self.engine
                    .join("engine")
                    .join("blowhorn.py")
                    .into_os_string(),
            ]
        } else {
            vec![self.engine.join("bin").join("blowhorn").into_os_string()]
        };
        argv.extend(args.iter().map(OsString::from));
        argv
    }

    /// The CLI with `args`, in its own dir and env, reading nothing from stdin.
    fn command(&self, args: &[&str]) -> Command {
        let argv = self.argv(args);
        let mut cmd = Command::new(&argv[0]);
        cmd.args(&argv[1..])
            .env_clear()
            .envs(self.env.iter().map(|(k, v)| (k, v)))
            .current_dir(&self.dir)
            .stdin(Stdio::null());
        cmd
    }

    /// The exit code and the last JSON object the CLI printed.
    pub fn run(&self, args: &[&str], timeout: Duration) -> Res<(i32, Map<String, Value>)> {
        let what = format!("blowhorn {}", args.join(" "));
        let (code, stdout, stderr) = capture(self.command(args), timeout, &what)?;
        match trailing_json(&stdout) {
            Some(answer) => Ok((code, answer)),
            None => fail(format!(
                "`{what}` exited {code} with no JSON answer: {}",
                tail(&stderr, 300)
            )),
        }
    }

    /// `auth login` flags for a browserless run with the answer on 127.0.0.1.
    ///
    /// Releases with `--redirect` (up to the provider-token flow) need
    /// `--redirect loopback`; the PKCE sign-in always answers on the loopback,
    /// and `--json` alone opens no browser.
    pub fn login_args(&self) -> Res<Vec<&'static str>> {
        let what = "blowhorn auth login --help";
        let (code, stdout, stderr) = capture(
            self.command(&["auth", "login", "--help"]),
            Duration::from_secs(60),
            what,
        )?;
        if code != 0 {
            return fail(format!("`{what}` exited {code}: {}", tail(&stderr, 300)));
        }
        Ok(if stdout.contains("--redirect") {
            vec!["--redirect", "loopback", "--json"]
        } else {
            vec!["--json"]
        })
    }

    /// Start `auth login` and wait for the authorize URL it prints first.
    pub fn start_login(&self, extra: &[&str]) -> Res<Login> {
        let mut args = vec!["auth", "login"];
        args.extend(self.login_args()?);
        args.extend_from_slice(extra);
        let what = format!("blowhorn {}", args.join(" "));
        let mut child = self
            .command(&args)
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .spawn()
            .map_err(|e| Failure(format!("could not start `{what}`: {e}")))?;

        let lines = Arc::new(Mutex::new(Vec::new()));
        let (first_tx, first) = mpsc::channel();
        let (done_tx, stdout_done) = mpsc::channel();
        let stdout = child.stdout.take();
        let kept = Arc::clone(&lines);
        thread::spawn(move || {
            if let Some(stdout) = stdout {
                let mut reader = BufReader::new(stdout);
                loop {
                    let mut raw = Vec::new();
                    match reader.read_until(b'\n', &mut raw) {
                        Ok(0) | Err(_) => break,
                        Ok(_) => {
                            let line = String::from_utf8_lossy(&raw).into_owned();
                            lock(&kept).push(line.clone());
                            // Only the first line is awaited; later sends find no receiver, which is fine.
                            let _ = first_tx.send(line);
                        }
                    }
                }
            }
            // `finish` may have stopped waiting for this; then nobody needs it.
            let _ = done_tx.send(());
        });
        let stderr = drain(child.stderr.take());

        let line = first.recv_timeout(AUTHORIZE_WAIT).unwrap_or_default();
        match authorize_url(&line) {
            Some(url) => Ok(Login {
                child,
                url,
                lines,
                stdout_done,
            }),
            None => {
                let code = stop(&mut child).map_or(-1, exit_code);
                let said = stderr.recv_timeout(DRAIN).unwrap_or_default();
                fail(format!(
                    "auth login printed no authorize line (exit {code}): {}",
                    tail(&said, 300)
                ))
            }
        }
    }

    pub fn kept_token(&self) -> Res<String> {
        fs::read_to_string(self.dir.join("cloud-token"))
            .map(|t| t.trim().to_string())
            .map_err(|e| Failure(format!("could not read the kept token file: {}", e.kind())))
    }

    /// `api_token_id` from the isolated cloud.yaml.
    pub fn kept_token_id(&self) -> Res<String> {
        fs::read_to_string(self.dir.join("cloud.yaml"))
            .map(|t| token_id_from_yaml(&t))
            .map_err(|e| {
                Failure(format!(
                    "could not read the isolated cloud.yaml: {}",
                    e.kind()
                ))
            })
    }
}

impl Drop for Cli {
    fn drop(&mut self) {
        // The dir may hold the CLI's token file.
        if let Err(e) = fs::remove_dir_all(&self.dir) {
            eprintln!("warn could not remove {}: {e}", self.dir.display());
        }
    }
}

impl Login {
    /// Wait for `auth login` to exit; returns its exit code and everything it printed.
    pub fn finish(&mut self, timeout: Duration) -> Res<(i32, String)> {
        let deadline = Instant::now() + timeout;
        let code = loop {
            match self.child.try_wait() {
                Ok(Some(status)) => break exit_code(status),
                Ok(None) if Instant::now() < deadline => thread::sleep(POLL),
                Ok(None) => {
                    return fail(format!(
                        "auth login did not exit within {} s after the loopback answer",
                        timeout.as_secs_f64()
                    ));
                }
                Err(e) => return fail(format!("could not wait for auth login: {e}")),
            }
        };
        // A grandchild may keep stdout open; its last lines are not worth a hang.
        let _ = self.stdout_done.recv_timeout(DRAIN);
        Ok((code, lock(&self.lines).join("")))
    }
}

impl Drop for Login {
    fn drop(&mut self) {
        stop(&mut self.child);
    }
}

/// `api_token_id` from a flat `key: value` file.
pub fn token_id_from_yaml(text: &str) -> String {
    text.lines()
        .filter_map(|line| line.split_once(':'))
        .find(|(key, _)| key.trim() == "api_token_id")
        .map(|(_, value)| value.trim().trim_matches(['\'', '"']).to_string())
        .unwrap_or_default()
}

/// The CLI's final answer: a pretty-printed object, else the last line that is one.
pub fn trailing_json(stdout: &str) -> Option<Map<String, Value>> {
    let pretty = stdout.find("{\n").map(|i| &stdout[i..]);
    pretty
        .into_iter()
        .chain(stdout.trim().lines().rev())
        .find_map(|candidate| match serde_json::from_str(candidate) {
            Ok(Value::Object(answer)) => Some(answer),
            _ => None,
        })
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::fs;
    use std::os::unix::fs::PermissionsExt;
    use std::sync::atomic::{AtomicUsize, Ordering};
    use std::time::Instant;

    const AUTHORIZE: &str = r#"{"authorize_url": "https://cloud.example.invalid/login?source=abc", "event": "authorize", "intent": "sign-in"}"#;

    /// A fake engine root, removed when dropped.
    struct Fake(PathBuf);

    impl Drop for Fake {
        fn drop(&mut self) {
            let _ = fs::remove_dir_all(&self.0);
        }
    }

    fn root() -> PathBuf {
        static N: AtomicUsize = AtomicUsize::new(0);
        let n = N.fetch_add(1, Ordering::Relaxed);
        let root = std::env::temp_dir().join(format!("bh-smoke-fake-{}-{n}", std::process::id()));
        fs::create_dir_all(root.join("bin")).unwrap();
        root
    }

    fn script(path: &Path, body: &str) {
        fs::write(path, format!("#!/bin/sh\n{body}\n")).unwrap();
        fs::set_permissions(path, fs::Permissions::from_mode(0o755)).unwrap();
    }

    /// A 3.0 engine whose bin/blowhorn runs `body`.
    fn rust_engine(body: &str) -> Fake {
        let root = root();
        script(&root.join("bin/blowhorn"), body);
        fs::write(
            root.join("RUST_ENGINE"),
            "A Blowhorn engine with no Python\n",
        )
        .unwrap();
        Fake(root)
    }

    /// A 2.x engine: bin/python drops the engine/blowhorn.py argument, then runs `body`.
    fn python_engine(body: &str) -> Fake {
        let root = root();
        fs::create_dir_all(root.join("engine")).unwrap();
        fs::write(root.join("engine/blowhorn.py"), "").unwrap();
        script(&root.join("bin/python"), &format!("shift\n{body}"));
        Fake(root)
    }

    /// An engine that answers `auth login --help` with `help` and runs `body` otherwise.
    fn login_engine(help: &str, body: &str) -> Fake {
        rust_engine(&format!(
            "case \" $* \" in *\" --help \"*) echo '{help}'; exit 0 ;; esac\n{body}"
        ))
    }

    fn os(list: &[&str]) -> Vec<OsString> {
        list.iter().map(OsString::from).collect()
    }

    #[test]
    fn argv_runs_the_engine_each_release_ships() {
        let py = python_engine("exit 0");
        let cli = Cli::new(&py.0, None).unwrap();
        let want = vec![
            py.0.join("bin/python").into_os_string(),
            py.0.join("engine/blowhorn.py").into_os_string(),
        ];
        assert_eq!(
            cli.argv(&["auth", "status"]),
            [want, os(&["auth", "status"])].concat()
        );

        let rust = rust_engine("exit 0");
        let cli = Cli::new(&rust.0, None).unwrap();
        assert_eq!(
            cli.argv(&["auth", "status"]),
            [
                vec![rust.0.join("bin/blowhorn").into_os_string()],
                os(&["auth", "status"])
            ]
            .concat()
        );
    }

    #[test]
    fn a_release_with_redirect_answers_on_the_loopback_route() {
        let fake = python_engine("echo 'Options: --redirect [loopback|app] --json'");
        assert_eq!(
            Cli::new(&fake.0, None).unwrap().login_args(),
            Ok(vec!["--redirect", "loopback", "--json"])
        );
    }

    #[test]
    fn a_pkce_release_needs_only_json() {
        let fake = rust_engine("echo 'Options: --sign-up --no-browser --json'");
        assert_eq!(
            Cli::new(&fake.0, None).unwrap().login_args(),
            Ok(vec!["--json"])
        );
    }

    #[test]
    fn a_failing_help_is_a_failure_not_a_guess() {
        let fake = rust_engine("echo 'Options: --redirect [loopback|app] --json'; exit 1");
        let err = Cli::new(&fake.0, None).unwrap().login_args().unwrap_err();
        assert!(err.0.contains("exited 1"), "{err}");
    }

    #[test]
    fn the_cli_answer_after_its_authorize_line_is_the_one_read() {
        let out = "{\"event\": \"authorize\", \"authorize_url\": \"https://x/login?source=s\"}\n{\n  \"ok\": true,\n  \"signed_in\": true\n}\n";
        let want: Map<String, Value> =
            serde_json::from_str(r#"{"ok": true, "signed_in": true}"#).unwrap();
        assert_eq!(trailing_json(out), Some(want));
        assert_eq!(trailing_json("ERROR: nothing\n"), None);
        let one_line: Map<String, Value> = serde_json::from_str(r#"{"ok": false}"#).unwrap();
        assert_eq!(trailing_json("starting\n{\"ok\": false}\n"), Some(one_line));
    }

    #[test]
    fn run_reads_the_last_json_and_the_exit_code() {
        let fake =
            rust_engine("echo '{\"event\":\"x\"}'\nprintf '{\\n  \"ok\": true\\n}\\n'\nexit 3");
        let (code, json) = Cli::new(&fake.0, None)
            .unwrap()
            .run(&["auth", "status", "--json"], Duration::from_secs(10))
            .unwrap();
        assert_eq!(code, 3);
        assert_eq!(json.get("ok"), Some(&Value::Bool(true)));
    }

    #[test]
    fn run_without_json_is_a_failure_with_stderr() {
        let fake = rust_engine("echo nothing >&2; exit 4");
        let err = Cli::new(&fake.0, None)
            .unwrap()
            .run(&["auth", "status", "--json"], Duration::from_secs(10))
            .unwrap_err();
        assert_eq!(
            err.0,
            "`blowhorn auth status --json` exited 4 with no JSON answer: nothing"
        );
    }

    #[test]
    fn run_stops_a_cli_that_hangs() {
        let fake = rust_engine("exec sleep 5");
        let started = Instant::now();
        let err = Cli::new(&fake.0, None)
            .unwrap()
            .run(&["auth", "status"], Duration::from_millis(300))
            .unwrap_err();
        assert!(err.0.contains("did not exit within"), "{err}");
        assert!(started.elapsed() < Duration::from_secs(4));
    }

    #[test]
    fn start_login_reads_the_authorize_line_and_finish_the_answer() {
        let fake = login_engine(
            "Options: --sign-up --json",
            &format!(
                "echo '{AUTHORIZE}'\nsleep 0.2\nprintf '{{\\n  \"ok\": true,\\n  \"signed_in\": true\\n}}\\n'"
            ),
        );
        let cli = Cli::new(&fake.0, None).unwrap();
        let mut login = cli.start_login(&[]).unwrap();
        assert_eq!(login.url, "https://cloud.example.invalid/login?source=abc");
        let (code, out) = login.finish(Duration::from_secs(10)).unwrap();
        assert_eq!(code, 0);
        assert_eq!(
            trailing_json(&out).unwrap().get("ok"),
            Some(&Value::Bool(true))
        );
    }

    #[test]
    fn a_login_without_an_authorize_line_is_a_failure_with_stderr() {
        let fake = login_engine("Options: --json", "echo oops >&2; exit 2");
        let err = Cli::new(&fake.0, None)
            .unwrap()
            .start_login(&[])
            .err()
            .unwrap();
        assert!(err.0.contains("printed no authorize line"), "{err}");
        assert!(err.0.contains("oops"), "{err}");
    }

    #[test]
    fn dropping_a_login_stops_the_cli() {
        let fake = login_engine(
            "Options: --json",
            &format!("echo '{AUTHORIZE}'\nexec sleep 30"),
        );
        let cli = Cli::new(&fake.0, None).unwrap();
        let started = Instant::now();
        let login = cli.start_login(&[]).unwrap();
        drop(login);
        assert!(started.elapsed() < Duration::from_secs(5));
    }

    #[test]
    fn the_token_id_is_read_from_a_flat_yaml() {
        assert_eq!(
            token_id_from_yaml("api_base: x\napi_token_id: 'abc'\n"),
            "abc"
        );
        assert_eq!(token_id_from_yaml("  api_token_id: \"abc\"\n"), "abc");
        assert_eq!(token_id_from_yaml("api_base: x\n"), "");
    }

    #[test]
    fn the_child_env_drops_secrets_and_sets_the_isolated_cloud() {
        let vars = [
            ("PATH", "/usr/bin"),
            ("BLOWHORN_SMOKE_PASSWORD", "pw"),
            ("BLOWHORN_CLOUD_TOKEN", "tok"),
            ("BLOWHORN_CLOUD_API_BASE", "old"),
            ("BLOWHORN_KEYCHAIN", "1"),
        ]
        .map(|(k, v)| (OsString::from(k), OsString::from(v)));
        let env = child_env(vars.into_iter(), Path::new("/tmp/dir"), Some("new"));
        let count = |k: &str, v: &str| env.iter().filter(|(ek, ev)| ek == k && ev == v).count();
        let keys = |k: &str| env.iter().filter(|(ek, _)| ek == k).count();
        assert_eq!(count("PATH", "/usr/bin"), 1);
        assert_eq!(keys("BLOWHORN_SMOKE_PASSWORD"), 0);
        assert_eq!(keys("BLOWHORN_CLOUD_TOKEN"), 0);
        assert_eq!(
            (keys("BLOWHORN_KEYCHAIN"), count("BLOWHORN_KEYCHAIN", "0")),
            (1, 1)
        );
        assert_eq!(
            (
                keys("BLOWHORN_RUN_SOURCE"),
                count("BLOWHORN_RUN_SOURCE", "smoke")
            ),
            (1, 1)
        );
        assert_eq!(
            (
                keys("BLOWHORN_CLOUD_CONFIG_DIR"),
                count("BLOWHORN_CLOUD_CONFIG_DIR", "/tmp/dir")
            ),
            (1, 1)
        );
        assert_eq!(
            (
                keys("BLOWHORN_CLOUD_API_BASE"),
                count("BLOWHORN_CLOUD_API_BASE", "new")
            ),
            (1, 1)
        );
        assert_eq!(env.len(), 5);
    }
}
