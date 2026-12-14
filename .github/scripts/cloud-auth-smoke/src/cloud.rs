// SPDX-License-Identifier: AGPL-3.0-only
//! The person's part, over HTTPS: Cloud's own forms, with every redirect followed by hand.

use std::sync::LazyLock;

use regex::Regex;
use reqwest::Url;
use reqwest::blocking::Client;
use reqwest::header::LOCATION;
use reqwest::redirect::Policy;
use serde_json::{Map, Value};

use crate::{Failure, Res, TIMEOUT, UA, fail, log};

/// Cloud's native client consent page (meshery/schemas v1beta3/token): the
/// CLI's PKCE sign-in lands here once the account is signed in.
pub const NATIVE_AUTHORIZE_PATH: &str = "/api/identity/native/authorize";
/// Where the CLI listens for the answer; a walk stops there and never fetches it.
const LOOPBACK: &str = "http://127.0.0.1";
const HOPS: usize = 20;

static CONSENT_FORM: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r#"(?is)<form\b[^>]*\baction="([^"]*)"[^>]*>(.*?)</form>"#).expect("valid regex")
});
static HIDDEN_INPUT: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"(?i)<input\b[^>]*>").expect("valid regex"));
static ATTR: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r#"(?i)\b(type|name|value)="([^"]*)""#).expect("valid regex"));

/// Scheme, host, port and path only: queries carry challenges, flows and tokens.
pub fn redact(url: &str) -> String {
    match Url::parse(url) {
        Ok(u) => {
            let port = u.port().map(|p| format!(":{p}")).unwrap_or_default();
            format!(
                "{}://{}{port}{}",
                u.scheme(),
                u.host_str().unwrap_or_default(),
                u.path()
            )
        }
        Err(_) => "<unparseable URL>".to_string(),
    }
}

/// The cookie-keeping session that walks Cloud's pages; it follows no redirect on its own.
pub fn session() -> Res<Client> {
    Ok(Client::builder()
        .user_agent(UA)
        .timeout(TIMEOUT)
        .cookie_store(true)
        .redirect(Policy::none())
        .build()?)
}

/// A plain client for single requests, like a bare `requests.get`.
pub fn plain() -> Res<Client> {
    Ok(Client::builder().user_agent(UA).timeout(TIMEOUT).build()?)
}

/// Follow redirects by hand; stop at the loopback answer or a page. Returns the last URL.
pub fn walk(
    s: &Client,
    start: &str,
    form: Option<&[(String, String)]>,
    headers: &[(&'static str, String)],
) -> Res<String> {
    let mut url = start.to_string();
    let (mut form, mut headers) = (form, headers);
    for _ in 0..HOPS {
        if url.starts_with(LOOPBACK) {
            return Ok(url);
        }
        let mut req = match form {
            Some(f) => s.post(&url).form(f),
            None => s.get(&url),
        };
        for (k, v) in headers {
            req = req.header(*k, v);
        }
        let r = req.send().map_err(|e| {
            Failure(format!(
                "Cloud did not answer at {}: {}",
                redact(&url),
                e.without_url()
            ))
        })?;
        form = None;
        headers = &[];
        let here = Url::parse(&url).map_err(|_| Failure(format!("not a URL: {}", redact(&url))))?;
        let error = query_value(&here, "error");
        if here.path().trim_end_matches('/') == "/error" || error.is_some() {
            return fail(format!(
                "Cloud refused at {}: {}",
                redact(&url),
                error.unwrap_or_else(|| "no message".into())
            ));
        }
        let status = r.status().as_u16();
        let loc = r
            .headers()
            .get(LOCATION)
            .and_then(|v| v.to_str().ok())
            .filter(|l| !l.is_empty())
            .map(str::to_owned);
        if matches!(status, 301 | 302 | 303 | 307 | 308)
            && let Some(loc) = loc
        {
            url = here
                .join(&loc)
                .map_err(|_| {
                    Failure(format!(
                        "Cloud redirected to a bad address from {}",
                        redact(&url)
                    ))
                })?
                .to_string();
            continue;
        }
        if status != 200 {
            return fail(format!("Cloud answered HTTP {status} at {}", redact(&url)));
        }
        return Ok(url);
    }
    fail(format!(
        "more than {HOPS} redirects, last at {}",
        redact(&url)
    ))
}

/// First non-empty value of `key`, as Python's parse_qs reads it.
fn query_value(url: &Url, key: &str) -> Option<String> {
    url.query_pairs()
        .find(|(k, v)| k == key && !v.is_empty())
        .map(|(_, v)| v.into_owned())
}

pub fn origin(url: &str) -> String {
    Url::parse(url)
        .map(|u| u.origin().ascii_serialization())
        .unwrap_or_default()
}

/// The path of `url`, or "" when it does not parse.
pub fn path_of(url: &str) -> String {
    Url::parse(url)
        .map(|u| u.path().to_string())
        .unwrap_or_default()
}

pub fn flow_id(url: &str) -> Res<String> {
    Url::parse(url)
        .ok()
        .and_then(|u| query_value(&u, "flow"))
        .ok_or_else(|| Failure(format!("no Cloud flow on {}", redact(url))))
}

/// Cloud's flow of `kind` and its config, each an empty object when missing.
pub fn get_flow(s: &Client, base: &str, kind: &str, fid: &str) -> Res<(Value, Value)> {
    let r = s
        .get(format!("{base}/api/auth/flow"))
        .query(&[("type", kind), ("id", fid)])
        .send()?;
    let code = r.status().as_u16();
    if code != 200 {
        return fail(format!("Cloud's {kind} flow answered HTTP {code}"));
    }
    let body: Value = serde_json::from_str(&r.text()?).map_err(|_| {
        Failure(format!(
            "Cloud's {kind} flow answered with a body that is not JSON"
        ))
    })?;
    let object = |key: &str| match body.get(key) {
        Some(v) if !v.is_null() => v.clone(),
        _ => Value::Object(Map::new()),
    };
    Ok((object("flow"), object("config")))
}

/// The form field named `name`; the last one wins, as in drive.py's dict.
fn node<'a>(flow: &'a Value, name: &str) -> Option<&'a Value> {
    flow.get("nodes")?.as_array()?.iter().rev().find(|n| {
        n.get("attributes")
            .and_then(|a| a.get("name"))
            .and_then(Value::as_str)
            == Some(name)
    })
}

pub fn has_node(flow: &Value, name: &str) -> bool {
    node(flow, name).is_some()
}

pub fn csrf(flow: &Value) -> Res<String> {
    node(flow, "csrf_token")
        .and_then(|n| n.get("attributes")?.get("value")?.as_str())
        .map(str::to_owned)
        .ok_or_else(|| Failure("Cloud's form carried no CSRF token".into()))
}

pub fn action(flow: &Value) -> Res<String> {
    flow.get("action")
        .and_then(Value::as_str)
        .map(str::to_owned)
        .ok_or_else(|| Failure("Cloud's form carried no action".into()))
}

pub fn messages(flow: &Value) -> Vec<String> {
    let texts = |v: &Value| -> Vec<String> {
        let list = v
            .get("messages")
            .and_then(Value::as_array)
            .map(Vec::as_slice)
            .unwrap_or_default();
        list.iter()
            .filter_map(|m| m.get("text").and_then(Value::as_str))
            .map(str::to_owned)
            .collect()
    };
    let mut out = texts(flow);
    for n in flow
        .get("nodes")
        .and_then(Value::as_array)
        .into_iter()
        .flatten()
    {
        out.extend(texts(n));
    }
    out.retain(|t| !t.is_empty());
    out
}

/// Cloud's messages joined for a failure line, or "no message".
pub fn joined(messages: Vec<String>) -> String {
    if messages.is_empty() {
        "no message".to_string()
    } else {
        messages.join("; ")
    }
}

/// The action and hidden fields of Cloud's native consent form (the Allow button submits them as is).
pub fn consent_form(html: &str) -> Res<(String, Vec<(String, String)>)> {
    for form in CONSENT_FORM.captures_iter(html) {
        if html_unescape(&form[1]) != NATIVE_AUTHORIZE_PATH {
            continue;
        }
        let mut fields: Vec<(String, String)> = Vec::new();
        for tag in HIDDEN_INPUT.find_iter(&form[2]) {
            let (mut kind, mut name, mut value) = (String::new(), String::new(), String::new());
            for attr in ATTR.captures_iter(tag.as_str()) {
                let v = html_unescape(&attr[2]);
                match attr[1].to_ascii_lowercase().as_str() {
                    "type" => kind = v,
                    "name" => name = v,
                    _ => value = v,
                }
            }
            if !kind.eq_ignore_ascii_case("hidden") || name.is_empty() {
                continue;
            }
            // A repeated name keeps its place and takes the later value.
            match fields.iter_mut().find(|(k, _)| *k == name) {
                Some(field) => field.1 = value,
                None => fields.push((name, value)),
            }
        }
        return Ok((NATIVE_AUTHORIZE_PATH.to_string(), fields));
    }
    fail("Cloud's native sign-in consent page has no Allow form")
}

/// The entities Cloud's pages use; anything else stays as written.
pub fn html_unescape(s: &str) -> String {
    let mut out = String::with_capacity(s.len());
    let mut rest = s;
    while let Some(at) = rest.find('&') {
        out.push_str(&rest[..at]);
        rest = &rest[at..];
        // The entity's character and how many bytes `&name;` takes.
        let decoded = rest[1..]
            .find(';')
            .filter(|&end| end <= 10)
            .and_then(|end| Some((entity(&rest[1..=end])?, end + 2)));
        match decoded {
            Some((c, used)) => {
                out.push(c);
                rest = &rest[used..];
            }
            None => {
                out.push('&');
                rest = &rest[1..];
            }
        }
    }
    out.push_str(rest);
    out
}

/// The character an entity name (between `&` and `;`) stands for.
fn entity(name: &str) -> Option<char> {
    match name {
        "amp" => Some('&'),
        "lt" => Some('<'),
        "gt" => Some('>'),
        "quot" => Some('"'),
        "apos" => Some('\''),
        _ => {
            let number = name.strip_prefix('#')?;
            let (digits, radix) = match number.strip_prefix(['x', 'X']) {
                Some(hex) => (hex, 16),
                None => (number, 10),
            };
            if digits.is_empty() || !digits.chars().all(|c| c.is_digit(radix)) {
                return None;
            }
            char::from_u32(u32::from_str_radix(digits, radix).ok()?)
        }
    }
}

/// Choose Allow on Cloud's native consent page at `page`, as the browser would. Returns the loopback URL.
pub fn allow_native_consent(s: &Client, page: &str) -> Res<String> {
    let base = origin(page);
    // The page walk stopped at; it is rendered again, unchanged.
    let shown = s.get(page).send()?;
    let code = shown.status().as_u16();
    if code != 200 {
        return fail(format!(
            "Cloud's native sign-in consent page answered HTTP {code}"
        ));
    }
    let (action, fields) = consent_form(&shown.text()?)?;
    // Cloud refuses a cross-site post; a browser submitting its own form sends these.
    let headers = [
        ("Origin", base.clone()),
        ("Referer", page.to_string()),
        ("Sec-Fetch-Site", "same-origin".to_string()),
    ];
    let answer = walk(s, &format!("{base}{action}"), Some(&fields), &headers)?;
    if !answer.starts_with(LOOPBACK) {
        return fail(format!(
            "Allow on Cloud's consent page led to {}, not the CLI's 127.0.0.1 listener",
            redact(&answer)
        ));
    }
    Ok(answer)
}

/// From the CLI's authorize URL to the answer for its loopback. Returns the loopback URL.
pub fn sign_in_with_password(
    s: &Client,
    authorize_url: &str,
    email: &str,
    password: &str,
) -> Res<String> {
    let page = walk(s, authorize_url, None, &[])?;
    let base = origin(&page);
    if path_of(&page) != "/login" {
        return fail(format!(
            "the authorize URL led to {}, not Cloud's sign-in page",
            redact(&page)
        ));
    }
    let (flow, _) = get_flow(s, &base, "login", &flow_id(&page)?)?;
    if !has_node(&flow, "password") {
        return fail("Cloud's sign-in page offers no email and password sign-in");
    }
    let to = action(&flow)?;
    let fields = vec![
        ("csrf_token".to_string(), csrf(&flow)?),
        ("identifier".to_string(), email.to_string()),
        ("password".to_string(), password.to_string()),
        ("method".to_string(), "password".to_string()),
    ];
    let mut answer = walk(s, &format!("{base}{to}"), Some(&fields), &[])?;
    if path_of(&answer) == NATIVE_AUTHORIZE_PATH {
        log("ok   Cloud signed the account in and showed its native sign-in consent page");
        answer = allow_native_consent(s, &answer)?;
    }
    if !answer.starts_with(LOOPBACK) {
        let again = if answer.contains("flow=") {
            messages(&get_flow(s, &base, "login", &flow_id(&answer)?)?.0)
        } else {
            Vec::new()
        };
        return fail(format!(
            "sign-in stopped at {}: {}",
            redact(&answer),
            joined(again)
        ));
    }
    Ok(answer)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::Failure;
    use crate::mock::{Reply, serve};
    use serde_json::json;

    const CONSENT_PAGE: &str = r#"<!doctype html><html><body><h1>Allow blowhorn to sign in as a@example.com?</h1>
<form method="get" action="/search"><input type="hidden" name="q" value="decoy"></form>
<form method="post" action="/api/identity/native/authorize">
<input type="hidden" name="clientName" value="blowhorn">
<input type="hidden" name="port" value="53682">
<input type="hidden" name="codeChallenge" value="abc-_123">
<input type="hidden" name="codeChallengeMethod" value="S256">
<input type="hidden" name="state" value="s&amp;t">
<input type="text" name="ignored" value="x">
<button type="submit">Allow</button><a href="/">Cancel</a>
</form></body></html>"#;

    fn pairs(list: &[(&str, &str)]) -> Vec<(String, String)> {
        list.iter()
            .map(|(k, v)| (k.to_string(), v.to_string()))
            .collect()
    }

    #[test]
    fn a_logged_url_keeps_host_and_path_and_drops_every_query_value() {
        assert_eq!(
            redact("http://127.0.0.1:5999/callback?bh_state=s&token=SECRET&ref=r"),
            "http://127.0.0.1:5999/callback"
        );
        assert!(
            !redact("https://cloud.blowhorn.ai/login?flow=f&login_challenge=SECRET")
                .contains("SECRET")
        );
        assert_eq!(
            redact("https://user:SECRET@cloud.blowhorn.ai/login"),
            "https://cloud.blowhorn.ai/login"
        );
        assert_eq!(redact("not a url SECRET"), "<unparseable URL>");
    }

    #[test]
    fn a_page_without_a_flow_is_a_failure_that_names_the_page() {
        let err = flow_id("https://cloud.blowhorn.ai/registered?secret=1").unwrap_err();
        assert!(
            err.0.contains("https://cloud.blowhorn.ai/registered"),
            "{err}"
        );
        assert!(!err.0.contains("secret"), "{err}");
        assert!(flow_id("https://cloud.blowhorn.ai/login?flow=").is_err());
        assert_eq!(
            flow_id("https://cloud.blowhorn.ai/login?flow=f"),
            Ok("f".into())
        );
    }

    #[test]
    fn messages_gather_the_flow_and_its_fields() {
        let flow = json!({
            "messages": [{"text": "Account not active yet. Did you forget to verify your email address?"}],
            "nodes": [{"attributes": {"name": "password"}, "messages": [{"text": "too short"}, {"text": ""}]}]
        });
        assert_eq!(messages(&flow).len(), 2);
        assert_eq!(
            joined(messages(&flow)),
            "Account not active yet. Did you forget to verify your email address?; too short"
        );
        assert_eq!(joined(Vec::new()), "no message");
    }

    #[test]
    fn allow_submits_the_native_forms_hidden_fields_unchanged() {
        let (action, fields) = consent_form(CONSENT_PAGE).unwrap();
        assert_eq!(action, "/api/identity/native/authorize");
        assert_eq!(
            fields,
            pairs(&[
                ("clientName", "blowhorn"),
                ("port", "53682"),
                ("codeChallenge", "abc-_123"),
                ("codeChallengeMethod", "S256"),
                ("state", "s&t"),
            ])
        );
    }

    #[test]
    fn a_page_without_the_native_form_is_a_failure() {
        let page = r#"<form action="/search"><input type="hidden" name="q" value="x"></form>"#;
        assert_eq!(
            consent_form(page),
            Err(Failure(
                "Cloud's native sign-in consent page has no Allow form".into()
            ))
        );
    }

    #[test]
    fn html_unescape_reads_the_entities_cloud_uses() {
        assert_eq!(html_unescape("s&amp;t"), "s&t");
        assert_eq!(html_unescape("&#39;&#x27;&quot;&lt;&gt;"), "''\"<>");
        assert_eq!(html_unescape("&nbsp;"), "&nbsp;");
        assert_eq!(html_unescape("a & b"), "a & b");
    }

    #[test]
    fn a_form_without_a_csrf_value_is_a_failure() {
        let missing = Err(Failure("Cloud's form carried no CSRF token".into()));
        assert_eq!(
            csrf(&json!({"nodes": [{"attributes": {"name": "password"}}]})),
            missing
        );
        assert_eq!(
            csrf(&json!({"nodes": [{"attributes": {"name": "csrf_token"}}]})),
            missing
        );
        assert_eq!(
            csrf(&json!({"nodes": [{"attributes": {"name": "csrf_token", "value": "t"}}]})),
            Ok("t".into())
        );
    }

    #[test]
    fn walk_follows_redirects_and_stops_at_the_loopback() {
        let m = serve(|base| {
            vec![
                (
                    "GET",
                    "/a".into(),
                    Reply::redirect(302, &format!("{base}/b")),
                ),
                (
                    "GET",
                    "/b".into(),
                    Reply::redirect(303, "http://127.0.0.1:5999/callback?code=c"),
                ),
            ]
        });
        let got = walk(&session().unwrap(), &format!("{}/a", m.base), None, &[]);
        assert_eq!(got, Ok("http://127.0.0.1:5999/callback?code=c".into()));
        assert_eq!(m.seen().len(), 2);
    }

    #[test]
    fn walk_joins_a_relative_location() {
        let m = serve(|_| {
            vec![
                ("GET", "/a".into(), Reply::redirect(302, "/b")),
                ("GET", "/b".into(), Reply::ok("page")),
            ]
        });
        assert_eq!(
            walk(&session().unwrap(), &format!("{}/a", m.base), None, &[]),
            Ok(format!("{}/b", m.base))
        );
    }

    #[test]
    fn walk_posts_once_then_gets() {
        let m = serve(|_| {
            vec![
                ("POST", "/a".into(), Reply::redirect(303, "/b")),
                ("GET", "/b".into(), Reply::ok("done")),
            ]
        });
        let form = pairs(&[("csrf_token", "t"), ("password", "p w")]);
        let got = walk(
            &session().unwrap(),
            &format!("{}/a", m.base),
            Some(&form),
            &[("Origin", m.base.clone())],
        );
        assert_eq!(got, Ok(format!("{}/b", m.base)));
        let seen = m.seen();
        assert_eq!(seen.len(), 2);
        assert_eq!(seen[0].method, "POST");
        assert_eq!(seen[0].body, "csrf_token=t&password=p+w");
        assert_eq!(seen[0].header("origin"), Some(m.base.as_str()));
        assert_eq!(seen[1].method, "GET");
        assert_eq!(seen[1].body, "");
        assert_eq!(seen[1].header("origin"), None);
    }

    #[test]
    fn walk_keeps_cookies_across_hops() {
        let m = serve(|_| {
            vec![
                (
                    "GET",
                    "/set".into(),
                    Reply::redirect(302, "/check").with_header("Set-Cookie", "sid=1; Path=/"),
                ),
                ("GET", "/check".into(), Reply::ok("ok")),
            ]
        });
        walk(&session().unwrap(), &format!("{}/set", m.base), None, &[]).unwrap();
        let seen = m.seen();
        assert_eq!(seen.len(), 2);
        assert_eq!(seen[1].header("cookie"), Some("sid=1"));
    }

    #[test]
    fn walk_stops_at_clouds_error_page() {
        let m = serve(|_| {
            vec![
                ("GET", "/error".into(), Reply::ok("refused")),
                ("GET", "/ok".into(), Reply::ok("fine")),
            ]
        });
        let s = session().unwrap();
        let got = walk(
            &s,
            &format!("{}/error?error=access_denied&error_description=x", m.base),
            None,
            &[],
        );
        assert_eq!(
            got,
            Err(Failure(format!(
                "Cloud refused at {}/error: access_denied",
                m.base
            )))
        );
        let blank = format!("{}/ok?error=", m.base);
        assert_eq!(walk(&s, &blank, None, &[]), Ok(blank.clone()));
    }

    #[test]
    fn walk_names_an_unexpected_status_without_the_query() {
        let m = serve(|_| vec![("GET", "/x".into(), Reply::status(500))]);
        let got = walk(
            &session().unwrap(),
            &format!("{}/x?secret=1", m.base),
            None,
            &[],
        );
        assert_eq!(
            got,
            Err(Failure(format!("Cloud answered HTTP 500 at {}/x", m.base)))
        );
    }

    #[test]
    fn walk_gives_up_after_twenty_redirects() {
        let m = serve(|_| vec![("GET", "/loop".into(), Reply::redirect(302, "/loop"))]);
        let err = walk(&session().unwrap(), &format!("{}/loop", m.base), None, &[]).unwrap_err();
        assert!(
            err.0.starts_with("more than 20 redirects, last at"),
            "{err}"
        );
        assert_eq!(m.seen().len(), 20);
    }

    fn login_routes(after_login: Reply, messages: &str) -> Vec<(&'static str, String, Reply)> {
        let flow = format!(
            r#"{{"flow":{{"action":"/self-service/login?flow=F","nodes":[{{"attributes":{{"name":"csrf_token","value":"tok"}}}},{{"attributes":{{"name":"identifier"}}}},{{"attributes":{{"name":"password"}}}}]{messages}}},"config":{{}}}}"#
        );
        vec![
            ("GET", "/login".into(), Reply::ok("sign in")),
            ("GET", "/api/auth/flow".into(), Reply::ok(&flow)),
            ("POST", "/self-service/login".into(), after_login),
            ("GET", NATIVE_AUTHORIZE_PATH.into(), Reply::ok(CONSENT_PAGE)),
            (
                "POST",
                NATIVE_AUTHORIZE_PATH.into(),
                Reply::redirect(302, "http://127.0.0.1:5999/callback?code=c"),
            ),
        ]
    }

    #[test]
    fn sign_in_fills_the_form_and_allows_the_native_consent() {
        let m = serve(|_| {
            login_routes(
                Reply::redirect(303, "/api/identity/native/authorize?clientName=blowhorn"),
                "",
            )
        });
        let start = format!("{}/login?source=abc&flow=F", m.base);
        let got = sign_in_with_password(
            &session().unwrap(),
            &start,
            "smoke@example.com",
            "pw-SECRET",
        );
        assert_eq!(got, Ok("http://127.0.0.1:5999/callback?code=c".into()));
        let seen = m.seen();
        let login = seen
            .iter()
            .find(|r| r.method == "POST" && r.target.starts_with("/self-service/login"))
            .unwrap();
        for part in [
            "csrf_token=tok",
            "identifier=smoke%40example.com",
            "password=pw-SECRET",
            "method=password",
        ] {
            assert!(
                login.body.split('&').any(|p| p == part),
                "{part} not in the login post"
            );
        }
        let consent = seen
            .iter()
            .find(|r| r.method == "POST" && r.target == NATIVE_AUTHORIZE_PATH)
            .unwrap();
        assert!(
            consent.body.split('&').any(|p| p == "state=s%26t"),
            "{}",
            consent.body
        );
        assert_eq!(consent.header("origin"), Some(m.base.as_str()));
        assert_eq!(consent.header("sec-fetch-site"), Some("same-origin"));
        assert!(
            consent
                .header("referer")
                .unwrap()
                .starts_with(&format!("{}{NATIVE_AUTHORIZE_PATH}", m.base))
        );
    }

    #[test]
    fn a_refused_sign_in_names_clouds_message_and_no_secret() {
        let said = r#","messages":[{"text":"The provided credentials are invalid."}]"#;
        let m = serve(|_| login_routes(Reply::redirect(303, "/login?flow=f2"), said));
        let start = format!("{}/login?source=abc&flow=F", m.base);
        let err = sign_in_with_password(
            &session().unwrap(),
            &start,
            "smoke@example.com",
            "pw-SECRET",
        )
        .unwrap_err();
        assert_eq!(
            err,
            Failure(format!(
                "sign-in stopped at {}/login: The provided credentials are invalid.",
                m.base
            ))
        );
        assert!(!err.0.contains("pw-SECRET") && !err.0.contains("smoke@example.com"));
    }
}
