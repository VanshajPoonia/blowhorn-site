// SPDX-License-Identifier: AGPL-3.0-only
//! Drive the shipped Blowhorn CLI's Cloud sign-in end to end, with no browser.
//!
//! Runs the bundled engine of a Blowhorn release (the same `blowhorn auth ...`
//! a user runs) against Blowhorn Cloud, and plays the person's part over plain
//! HTTPS: it opens the authorize URL the CLI prints, fills in Cloud's own email
//! and password form, follows Hydra's consent and Cloud's callback, answers
//! Cloud's native sign-in consent page with Allow (releases that sign in with
//! PKCE), and hands the answer to the CLI's 127.0.0.1 listener, exactly where a
//! browser would.
//!
//! ```text
//! cloud-auth-smoke signin  --engine DIR --cloud URL   # login, status, logout, revoked token refused
//! cloud-auth-smoke signup  --engine DIR --cloud URL   # a fresh account through Cloud's sign-up
//! cloud-auth-smoke default --engine DIR --cloud URL   # the CLI's default Cloud is URL
//! ```
//!
//! The engine dir holds bin/blowhorn (3.0) or bin/python engine/blowhorn.py (2.x).
//! The account comes from BLOWHORN_SMOKE_EMAIL and BLOWHORN_SMOKE_PASSWORD.
//! Every CLI run gets its own config dir, runs there, and never touches a Keychain. Nothing
//! here prints a password, a token or a cookie.

mod cli;
mod cloud;
#[cfg(test)]
mod mock;

use std::fmt;
use std::path::{Path, PathBuf};
use std::process::ExitCode;
use std::time::{Duration, SystemTime, UNIX_EPOCH};

use reqwest::blocking::Client;
use serde_json::Value;

use crate::cli::{Cli, trailing_json};
use crate::cloud::{
    action, csrf, flow_id, get_flow, has_node, joined, messages, origin, path_of, plain, redact,
    session, sign_in_with_password, walk,
};

pub const UA: &str = "blowhorn-cloud-auth-smoke/1";
pub const TIMEOUT: Duration = Duration::from_secs(30);

/// Set by `make cloud-auth-smoke` for a release up to 1.24.0, which predates the
/// cloud.blowhorn.ai default and the revoke fix: those two become warnings.
const PREDATES_FIXES: &str = "BLOWHORN_PREDATES_CLOUD_FIXES";

const USAGE: &str =
    "usage: cloud-auth-smoke {signin,signup,default} --engine DIR [--cloud URL] [--signup-tag TAG]";
const DEFAULT_CLOUD: &str = "https://cloud.blowhorn.ai";
/// How long one `blowhorn auth ...` run may take.
const RUN_TIMEOUT: Duration = Duration::from_secs(120);

/// One sentence naming what did not work.
#[derive(Debug, PartialEq)]
pub struct Failure(pub String);

impl fmt::Display for Failure {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(&self.0)
    }
}

impl From<reqwest::Error> for Failure {
    fn from(e: reqwest::Error) -> Self {
        // without_url: reqwest's message would print the URL with its query (flow ids, the loopback code).
        Failure(format!("the request failed: {}", e.without_url()))
    }
}

pub type Res<T> = Result<T, Failure>;

pub fn fail<T>(msg: impl Into<String>) -> Res<T> {
    Err(Failure(msg.into()))
}

pub fn log(msg: &str) {
    println!("{msg}");
}

pub fn warn(msg: &str) {
    println!("warn {msg}");
    if on_actions() {
        println!("::warning::{msg}");
    }
}

fn on_actions() -> bool {
    std::env::var_os("GITHUB_ACTIONS").is_some_and(|v| !v.is_empty())
}

#[derive(Debug)]
enum Parsed {
    Run(Args),
    Help,
}

#[derive(Debug, PartialEq)]
struct Args {
    check: Check,
    engine: PathBuf,
    cloud: String,
    signup_tag: String,
}

#[derive(Debug, PartialEq, Clone, Copy)]
enum Check {
    Signin,
    Signup,
    Default,
}

/// The command line, with argparse's rules and messages.
fn parse_args(args: &[String]) -> Result<Parsed, String> {
    let (mut check, mut engine, mut cloud, mut signup_tag) = (None, None, None, None);
    let mut rest = args.iter();
    while let Some(arg) = rest.next() {
        if arg == "-h" || arg == "--help" {
            return Ok(Parsed::Help);
        }
        let flag = ["--engine", "--cloud", "--signup-tag"]
            .into_iter()
            .find(|f| arg == f || arg.starts_with(&format!("{f}=")));
        if let Some(flag) = flag {
            let value = match arg.split_once('=') {
                Some((_, v)) => v.to_string(),
                None => rest
                    .next()
                    .filter(|v| !v.starts_with('-'))
                    .cloned()
                    .ok_or_else(|| format!("argument {flag}: expected one argument"))?,
            };
            match flag {
                "--engine" => engine = Some(value),
                "--cloud" => cloud = Some(value),
                _ => signup_tag = Some(value),
            }
        } else if arg.starts_with('-') || check.is_some() {
            return Err(format!("unrecognized arguments: {arg}"));
        } else {
            check = Some(match arg.as_str() {
                "signin" => Check::Signin,
                "signup" => Check::Signup,
                "default" => Check::Default,
                _ => {
                    return Err(format!(
                        "argument check: invalid choice: '{arg}' (choose from 'signin', 'signup', 'default')"
                    ));
                }
            });
        }
    }
    let check = check.ok_or("the following arguments are required: check")?;
    let engine = engine.ok_or("the following arguments are required: --engine")?;
    let cloud = cloud.unwrap_or_else(|| DEFAULT_CLOUD.to_string());
    Ok(Parsed::Run(Args {
        check,
        engine: PathBuf::from(engine),
        cloud: cloud.trim_end_matches('/').to_string(),
        signup_tag: signup_tag.unwrap_or_default(),
    }))
}

/// Python's truthiness: null, false, "", 0, {} and [] are false, as is a missing value.
fn truthy(v: Option<&Value>) -> bool {
    match v {
        None | Some(Value::Null) => false,
        Some(Value::Bool(b)) => *b,
        Some(Value::Number(n)) => n.as_f64().is_some_and(|f| f != 0.0),
        Some(Value::String(s)) => !s.is_empty(),
        Some(Value::Array(a)) => !a.is_empty(),
        Some(Value::Object(o)) => !o.is_empty(),
    }
}

fn is_true(v: Option<&Value>) -> bool {
    matches!(v, Some(Value::Bool(true)))
}

/// A CLI answer field for a log line: a string bare, anything else as JSON.
fn shown(v: Option<&Value>) -> String {
    match v {
        Some(Value::String(s)) => s.clone(),
        Some(v) => v.to_string(),
        None => Value::Null.to_string(),
    }
}

/// Python's `value or fallback` for a CLI answer field.
fn shown_or(v: Option<&Value>, fallback: impl fmt::Display) -> String {
    if truthy(v) {
        shown(v)
    } else {
        fallback.to_string()
    }
}

/// The smoke account from `get` (the environment), or the secrets failure.
fn account_from(get: impl Fn(&str) -> Option<String>) -> Res<(String, String)> {
    let email = get("BLOWHORN_SMOKE_EMAIL").unwrap_or_default();
    let password = get("BLOWHORN_SMOKE_PASSWORD").unwrap_or_default();
    if email.is_empty() || password.is_empty() {
        return fail("set BLOWHORN_SMOKE_EMAIL and BLOWHORN_SMOKE_PASSWORD (Actions secrets)");
    }
    Ok((email, password))
}

/// The smoke mailbox with a `+bh-reg-<tag>` suffix, so each sign-up is a new account.
fn fresh_address(email: &str, tag: &str) -> String {
    let (local, domain) = email.split_once('@').unwrap_or((email, ""));
    let mailbox = local.split('+').next().unwrap_or(local);
    format!("{mailbox}+bh-reg-{tag}@{domain}")
}

fn unix_seconds() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map_or(0, |d| d.as_secs())
}

fn profile_status(plain: &Client, base: &str, token: &str) -> Res<u16> {
    let r = plain
        .get(format!("{base}/api/identity/users/profile"))
        .bearer_auth(token)
        .send()?;
    Ok(r.status().as_u16())
}

/// The fields to post on `flow`: its CSRF token, then `extra`.
fn form(flow: &Value, extra: &[(&str, &str)]) -> Res<Vec<(String, String)>> {
    let mut fields = vec![("csrf_token".to_string(), csrf(flow)?)];
    fields.extend(extra.iter().map(|(k, v)| (k.to_string(), v.to_string())));
    Ok(fields)
}

fn check_signin(engine: &Path, cloud: &str, email: &str, password: &str) -> Res<()> {
    // Declared before `login`, so the CLI is stopped before its config dir is removed.
    let cli = Cli::new(engine, Some(cloud))?;
    let mut login = cli.start_login(&[])?;
    if !login.url.starts_with(&format!("{cloud}/login?source=")) {
        return fail(format!(
            "auth login opened {}, not {cloud}/login",
            redact(&login.url)
        ));
    }
    log(&format!(
        "ok   auth login printed its authorize URL on {}",
        redact(&login.url)
    ));
    let answer = sign_in_with_password(&session()?, &login.url, email, password)?;
    log("ok   Cloud signed the account in and answered on 127.0.0.1");
    let plain = plain()?;
    // The browser's last hop: the CLI's own listener.
    let code = plain.get(&answer).send()?.status().as_u16();
    if code != 200 {
        return fail(format!("the CLI's loopback listener answered HTTP {code}"));
    }
    let (exit, out) = login.finish(RUN_TIMEOUT)?;
    let answered = trailing_json(&out).unwrap_or_default();
    if exit != 0 || !is_true(answered.get("ok")) || !is_true(answered.get("signed_in")) {
        return fail(format!(
            "auth login ended with exit {exit}: {}",
            shown_or(answered.get("error"), "no final answer")
        ));
    }
    if answered.get("token_store").and_then(Value::as_str) != Some("file")
        || !cli.dir.join("cloud-token").is_file()
    {
        return fail("auth login did not keep its token in the isolated config dir");
    }
    let name = answered
        .get("display_name")
        .and_then(Value::as_str)
        .unwrap_or_default();
    if name.to_lowercase() != email.to_lowercase() {
        return fail("auth login named a different account than the one that signed in");
    }
    log(&format!(
        "ok   auth login kept a Blowhorn API token (entitled: {})",
        shown(answered.get("entitled"))
    ));

    let token = cli.kept_token()?;
    let token_id = cli.kept_token_id()?;
    if profile_status(&plain, cloud, &token)? != 200 {
        return fail("Cloud refused the kept Blowhorn API token");
    }
    log("ok   the kept API token reads the account's profile");

    let (exit, status) = cli.run(&["auth", "status", "--json"], RUN_TIMEOUT)?;
    if exit != 0 || !(truthy(status.get("signed_in")) || truthy(status.get("token_configured"))) {
        return fail(format!("auth status does not see the sign-in: exit {exit}"));
    }
    log("ok   auth status sees the sign-in");

    let (exit, out) = cli.run(&["auth", "logout", "--json"], RUN_TIMEOUT)?;
    if exit != 0 || !is_true(out.get("ok")) {
        return fail(format!(
            "auth logout failed: {}",
            shown_or(out.get("error"), exit)
        ));
    }
    if cli.dir.join("cloud-token").exists() {
        return fail("auth logout left the token file behind");
    }
    let mut code = profile_status(&plain, cloud, &token)?;
    let predates = std::env::var(PREDATES_FIXES).is_ok_and(|v| v == "1");
    if !matches!(code, 401 | 403) && predates && out.get("revoked") == Some(&Value::Bool(false)) {
        // Releases up to 1.24.0 send the revoke as `id`, which Cloud ignores.
        // Say so, and revoke the token the way Cloud reads it so none stays live.
        let gone = plain
            .delete(format!("{cloud}/api/identity/tokens"))
            .query(&[("tokenId", token_id.as_str())])
            .bearer_auth(&token)
            .send()?
            .status()
            .as_u16();
        warn(&format!(
            "this release's auth logout does not revoke its API token (fixed after 1.24.0); revoked it directly (HTTP {gone})"
        ));
        code = profile_status(&plain, cloud, &token)?;
    }
    if !matches!(code, 401 | 403) {
        return fail(format!(
            "Cloud still accepts the API token auth logout revoked (HTTP {code})"
        ));
    }
    log(&format!(
        "ok   the API token is revoked (Cloud now answers HTTP {code}) and auth logout forgot it"
    ));
    let (_, after) = cli.run(&["auth", "status", "--json"], RUN_TIMEOUT)?;
    if is_true(after.get("signed_in")) || is_true(after.get("token_configured")) {
        return fail("auth status still reports a sign-in after logout");
    }
    log("ok   auth status reports signed out");
    Ok(())
}

fn check_signup(engine: &Path, cloud: &str, email: &str, password: &str) -> Res<()> {
    let cli = Cli::new(engine, Some(cloud))?;
    let traits = [
        ("traits.email", email),
        ("traits.name.first_name", "Blowhorn"),
        ("traits.name.last_name", "Smoke"),
    ];
    {
        // `login` is dropped at the end of this block, which stops `auth login --sign-up`.
        let login = cli.start_login(&["--sign-up"])?;
        if !login.url.starts_with(&format!("{cloud}/")) {
            return fail(format!(
                "auth login --sign-up opened {}, not {cloud}",
                redact(&login.url)
            ));
        }
        log(&format!(
            "ok   auth login --sign-up printed its authorize URL on {}",
            redact(&login.url)
        ));
        let s = session()?;
        // The page the person lands on; its Sign up link keeps the return cookie.
        let page = walk(&s, &login.url, None, &[])?;
        let base = origin(&page);
        let reg_page = walk(
            &s,
            &format!("{base}/api/auth/flow/init?type=registration"),
            None,
            &[],
        )?;
        if path_of(&reg_page) != "/registration" {
            return fail(format!("Cloud's sign-up led to {}", redact(&reg_page)));
        }
        let (flow, config) = get_flow(&s, &base, "registration", &flow_id(&reg_page)?)?;
        if truthy(config.get("recaptchaSiteKey")) {
            return fail(
                "Cloud's sign-up on this host asks for reCAPTCHA, which no machine can pass",
            );
        }
        let missing: Vec<&str> = traits
            .iter()
            .map(|(k, _)| *k)
            .filter(|k| !has_node(&flow, k))
            .collect();
        if !missing.is_empty() {
            return fail(format!(
                "Cloud's sign-up form no longer asks for {missing:?}"
            ));
        }
        let to = action(&flow)?;
        let fields = form(
            &flow,
            &[traits.as_slice(), &[("method", "profile")]].concat(),
        )?;
        let step = walk(&s, &format!("{base}{to}"), Some(&fields), &[])?;
        let (flow, _) = get_flow(&s, &base, "registration", &flow_id(&step)?)?;
        if !has_node(&flow, "password") {
            return fail(format!(
                "Cloud's sign-up did not reach the password step: {}",
                joined(messages(&flow))
            ));
        }
        let to = action(&flow)?;
        let fields = form(
            &flow,
            &[
                traits.as_slice(),
                &[("password", password), ("method", "password")],
            ]
            .concat(),
        )?;
        let done = walk(&s, &format!("{base}{to}"), Some(&fields), &[])?;
        if path_of(&done) != "/registered" {
            let after = if done.contains("flow=") {
                messages(&get_flow(&s, &base, "registration", &flow_id(&done)?)?.0)
            } else {
                Vec::new()
            };
            return fail(format!(
                "Cloud's sign-up stopped at {}: {}",
                redact(&done),
                joined(after)
            ));
        }
        log("ok   Cloud created the account and showed its registered page");
    }

    // The new account exists and waits on its emailed code: its password
    // sign-in is sent to Cloud's verification page, whose flow says the code
    // went out, instead of signing in.
    let s = session()?;
    let page = walk(
        &s,
        &format!("{cloud}/api/auth/flow/init?type=login"),
        None,
        &[],
    )?;
    let base = origin(&page);
    let (flow, _) = get_flow(&s, &base, "login", &flow_id(&page)?)?;
    let to = action(&flow)?;
    let fields = form(
        &flow,
        &[
            ("identifier", email),
            ("password", password),
            ("method", "password"),
        ],
    )?;
    let answer = walk(&s, &format!("{base}{to}"), Some(&fields), &[])?;
    if path_of(&answer) != "/verification" {
        let said = if answer.contains("flow=") {
            messages(&get_flow(&s, &base, "login", &flow_id(&answer)?)?.0)
        } else {
            Vec::new()
        };
        return fail(format!(
            "the new account's sign-in went to {}, not email verification: {}",
            redact(&answer),
            joined(said)
        ));
    }
    let (verification, _) = get_flow(&s, &base, "verification", &flow_id(&answer)?)?;
    if verification.get("state").and_then(Value::as_str) != Some("sent_email") {
        return fail(format!(
            "Cloud's verification flow for the new account is {}, not sent_email",
            verification.get("state").unwrap_or(&Value::Null)
        ));
    }
    log(
        "ok   the new account must verify its email before it can sign in, and Cloud sent the code",
    );
    Ok(())
}

fn check_default(engine: &Path, cloud: &str) -> Res<()> {
    let (_, out) =
        Cli::new(engine, None)?.run(&["auth", "login", "--dry-run", "--json"], RUN_TIMEOUT)?;
    let want = format!("{cloud}/login");
    if out.get("login_url").and_then(Value::as_str) != Some(want.as_str()) {
        return fail(format!(
            "the CLI's default Cloud is {}, not {want}",
            shown(out.get("login_url"))
        ));
    }
    log(&format!("ok   the CLI signs in at {cloud} by default"));
    Ok(())
}

fn run(args: &Args) -> Res<()> {
    match args.check {
        Check::Default => check_default(&args.engine, &args.cloud),
        Check::Signin => {
            let (email, password) = account_from(|k| std::env::var(k).ok())?;
            check_signin(&args.engine, &args.cloud, &email, &password)
        }
        Check::Signup => {
            let (email, password) = account_from(|k| std::env::var(k).ok())?;
            let tag = if args.signup_tag.is_empty() {
                unix_seconds().to_string()
            } else {
                args.signup_tag.clone()
            };
            check_signup(
                &args.engine,
                &args.cloud,
                &fresh_address(&email, &tag),
                &password,
            )
        }
    }
}

fn main() -> ExitCode {
    let argv: Vec<String> = std::env::args_os()
        .skip(1)
        .map(|a| a.to_string_lossy().into_owned())
        .collect();
    let args = match parse_args(&argv) {
        Ok(Parsed::Run(args)) => args,
        Ok(Parsed::Help) => {
            println!("{USAGE}");
            return ExitCode::SUCCESS;
        }
        Err(e) => {
            eprintln!("{USAGE}\ncloud-auth-smoke: error: {e}");
            return ExitCode::from(2);
        }
    };
    match run(&args) {
        Ok(()) => ExitCode::SUCCESS,
        Err(f) => {
            println!("FAIL {f}");
            if on_actions() {
                println!("::error::{f}");
            }
            ExitCode::FAILURE
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn args(list: &[&str]) -> Result<Parsed, String> {
        parse_args(&list.iter().map(|a| a.to_string()).collect::<Vec<_>>())
    }

    fn run_args(list: &[&str]) -> Args {
        match args(list) {
            Ok(Parsed::Run(a)) => a,
            other => panic!("expected a run, got {other:?}"),
        }
    }

    #[test]
    fn parse_args_reads_flags_both_ways_and_trims_the_cloud() {
        let a = run_args(&["signin", "--engine", "/e", "--cloud", "https://c//"]);
        assert_eq!(
            a,
            Args {
                check: Check::Signin,
                engine: PathBuf::from("/e"),
                cloud: "https://c".into(),
                signup_tag: String::new()
            }
        );
        let a = run_args(&["--engine=/e", "default"]);
        assert_eq!(a.check, Check::Default);
        assert_eq!(a.engine, PathBuf::from("/e"));
        assert_eq!(a.cloud, DEFAULT_CLOUD);
        assert_eq!(
            run_args(&["signup", "--engine", "/e", "--signup-tag=7"]).signup_tag,
            "7"
        );
    }

    #[test]
    fn parse_args_refuses_what_argparse_refused() {
        assert_eq!(
            args(&["signin"]).unwrap_err(),
            "the following arguments are required: --engine"
        );
        assert_eq!(
            args(&["--engine", "/e"]).unwrap_err(),
            "the following arguments are required: check"
        );
        assert!(
            args(&["bogus", "--engine", "/e"])
                .unwrap_err()
                .contains("invalid choice")
        );
        assert_eq!(
            args(&["signin", "--engine"]).unwrap_err(),
            "argument --engine: expected one argument"
        );
        assert_eq!(
            args(&["signin", "--engine", "/e", "--nope"]).unwrap_err(),
            "unrecognized arguments: --nope"
        );
        assert_eq!(
            args(&["signin", "default", "--engine", "/e"]).unwrap_err(),
            "unrecognized arguments: default"
        );
        assert!(matches!(args(&["--help"]), Ok(Parsed::Help)));
        assert!(matches!(args(&["signin", "-h"]), Ok(Parsed::Help)));
    }

    #[test]
    fn a_fresh_address_keeps_the_mailbox_and_tags_it() {
        assert_eq!(
            fresh_address("smoke+abc@example.com", "123"),
            "smoke+bh-reg-123@example.com"
        );
        assert_eq!(
            fresh_address("smoke@example.com", "9"),
            "smoke+bh-reg-9@example.com"
        );
    }

    #[test]
    fn a_missing_secret_is_the_secrets_failure() {
        let get = |k: &str| (k == "BLOWHORN_SMOKE_EMAIL").then(|| "smoke@example.com".to_string());
        assert_eq!(
            account_from(get),
            Err(Failure(
                "set BLOWHORN_SMOKE_EMAIL and BLOWHORN_SMOKE_PASSWORD (Actions secrets)".into()
            ))
        );
        let empty = |k: &str| {
            Some(
                if k == "BLOWHORN_SMOKE_EMAIL" {
                    "smoke@example.com"
                } else {
                    ""
                }
                .to_string(),
            )
        };
        assert!(account_from(empty).is_err());
        let both = |k: &str| Some(format!("{k}-value"));
        assert!(account_from(both).is_ok());
    }

    #[test]
    fn truthy_matches_python() {
        for v in [
            json!(null),
            json!(false),
            json!(""),
            json!(0),
            json!(0.0),
            json!({}),
            json!([]),
        ] {
            assert!(!truthy(Some(&v)), "{v} should be falsy");
        }
        for v in [
            json!("x"),
            json!(true),
            json!(1),
            json!({"a": 1}),
            json!([0]),
        ] {
            assert!(truthy(Some(&v)), "{v} should be truthy");
        }
        assert!(!truthy(None));
    }
}
