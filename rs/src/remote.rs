//! The hosted wiki's client: with a remote configured, the verbs in `api::VERBS` run on the server
//! (`api.rs`) and print what they would print at home. The client sends its own directory, home and
//! host name, so scopes, `~` and a note's `cwd`/`host` mean what they mean locally; `--cwd` and
//! `--project` values are resolved here first, and `hook` reads its input here.
//!
//! Configuration, first match wins (`CONFIG` is `WIKI_CONFIG`, else `~/.config/wiki-memory`):
//! - `WIKI_REMOTE_URL`: the server (`http://HOST:PORT`); empty means local mode. The token is in
//!   `WIKI_REMOTE_TOKEN_FILE`, else `CONFIG/token`.
//! - `CONFIG/remote.json`: `{"url": "http://HOST:PORT", "token_file": "PATH"}`
//!   (`token_file` optional, same default).
//! - Neither: local mode.

use crate::api;
use crate::context::resolve_cwd;
use crate::http;
use crate::json::{self, V};
use crate::py::{self, J};
use std::io::{IsTerminal, Read, Write};
use std::net::{TcpStream, ToSocketAddrs};
use std::time::Duration;

pub struct Remote {
    /// `host:port`
    authority: String,
    /// The path prefix under which `/v1/run` lives, without a trailing slash.
    base: String,
    pub url: String,
    token: String,
}

/// The configured remote: None for local mode, Err for a configuration that cannot be used.
pub fn config(env: &crate::Env) -> Option<Result<Remote, String>> {
    let (url, token_file) = match std::env::var("WIKI_REMOTE_URL") {
        Ok(url) if url.is_empty() => return None,
        Ok(url) => (
            url,
            std::env::var("WIKI_REMOTE_TOKEN_FILE")
                .ok()
                .filter(|v| !v.is_empty())
                .map_or_else(|| api::default_token_file(env), |v| py::expanduser(&v)),
        ),
        Err(_) => {
            let f = env
                .config
                .join("remote.json")
                .to_string_lossy()
                .into_owned();
            let raw = match std::fs::read_to_string(&f) {
                Ok(raw) => raw,
                Err(e) if e.kind() == std::io::ErrorKind::NotFound => return None,
                Err(e) => return Some(Err(format!("{f}: {e}"))),
            };
            let Some(doc) = json::loads(&raw) else {
                return Some(Err(format!("{f}: not JSON")));
            };
            let Some(url) = doc.get("url").and_then(V::as_str) else {
                return Some(Err(format!("{f}: no \"url\"")));
            };
            let token_file = doc
                .get("token_file")
                .and_then(V::as_str)
                .map_or_else(|| api::default_token_file(env), py::expanduser);
            (url.to_string(), token_file)
        }
    };
    Some(parse_url(&url).and_then(|(authority, base)| {
        Ok(Remote {
            authority,
            base,
            url: url.clone(),
            token: api::read_token(&token_file)?,
        })
    }))
}

/// `http://host:port[/base]` -> (`host:port`, `/base`).
fn parse_url(url: &str) -> Result<(String, String), String> {
    let rest = url.strip_prefix("http://").ok_or_else(|| {
        format!("remote url {url:?} must start with http:// (Tailscale encrypts the link)")
    })?;
    let (authority, base) = rest.split_once('/').unwrap_or((rest, ""));
    if !authority
        .rsplit_once(':')
        .is_some_and(|(h, p)| !h.is_empty() && p.parse::<u16>().is_ok())
    {
        return Err(format!("remote url {url:?} needs a host and a port"));
    }
    let base = base.trim_end_matches('/');
    Ok((
        authority.to_string(),
        if base.is_empty() {
            String::new()
        } else {
            format!("/{base}")
        },
    ))
}

/// The host name notes carry: `WIKI_HOST`, else the system's.
fn hostname() -> String {
    if let Ok(h) = std::env::var("WIKI_HOST")
        && !h.is_empty()
    {
        return h;
    }
    let mut buf = [0u8; 256];
    // SAFETY: the buffer is writable for its length; gethostname NUL-terminates within it on success.
    let ok = unsafe { libc::gethostname(buf.as_mut_ptr().cast(), buf.len()) } == 0;
    let end = buf.iter().position(|&b| b == 0).unwrap_or(0);
    let name = if ok {
        String::from_utf8_lossy(&buf[..end]).into_owned()
    } else {
        String::new()
    };
    if name.is_empty() { "host".into() } else { name }
}

/// argv with every `--cwd`/`--project` value resolved against this machine, as the verb would here.
fn resolve_paths(argv: &[String]) -> Vec<String> {
    let mut out = argv.to_vec();
    let mut i = 1;
    while i < out.len() {
        let t = out[i].clone();
        if t == "--" {
            break;
        }
        if (t == "--cwd" || t == "--project") && i + 1 < out.len() && !out[i + 1].starts_with('-') {
            out[i + 1] = resolve_cwd(&out[i + 1]);
            i += 1;
        } else if let Some((flag, v)) = t.split_once('=')
            && (flag == "--cwd" || flag == "--project")
        {
            out[i] = format!("{flag}={}", resolve_cwd(v));
        }
        i += 1;
    }
    out
}

pub struct Answer {
    pub code: i32,
    pub stdout: String,
    pub stderr: String,
}

/// Run argv on the server for `cwd`.
pub fn call(
    r: &Remote,
    argv: &[String],
    cwd: &str,
    stdin: Option<String>,
) -> Result<Answer, String> {
    let body = py::dumps_ascii(&J::Obj(vec![
        ("argv", J::strs(argv)),
        ("cwd", J::s(cwd)),
        ("home", J::s(&py::home())),
        ("host", J::s(&hostname())),
        ("stdin", stdin.map_or(J::Null, J::Str)),
    ]));
    let addr = r
        .authority
        .to_socket_addrs()
        .map_err(|e| e.to_string())?
        .next()
        .ok_or("no address")?;
    let mut s =
        TcpStream::connect_timeout(&addr, Duration::from_secs(5)).map_err(|e| e.to_string())?;
    let _ = s.set_read_timeout(Some(Duration::from_secs(60)));
    let _ = s.set_write_timeout(Some(Duration::from_secs(30)));
    let auth = format!("Bearer {}", r.token);
    http::write_message(
        &mut s,
        &format!("POST {}/v1/run HTTP/1.1", r.base),
        &[
            ("Host", &r.authority),
            ("Authorization", &auth),
            ("Content-Type", "application/json"),
        ],
        body.as_bytes(),
    )
    .map_err(|e| e.to_string())?;
    let resp = http::read_message(&mut s, 256 << 20, true)?;
    let status = resp.start.split(' ').nth(1).unwrap_or_default();
    let text = String::from_utf8_lossy(&resp.body);
    if status != "200" {
        return Err(format!(
            "HTTP {status}: {}",
            text.lines().next().unwrap_or_default()
        ));
    }
    let doc = json::loads(&text).ok_or("the answer is not JSON")?;
    let field = |k: &str| {
        doc.get(k)
            .and_then(V::as_str)
            .unwrap_or_default()
            .to_string()
    };
    let Some(V::Int(code)) = doc.get("code") else {
        return Err("the answer has no exit code".into());
    };
    Ok(Answer {
        code: i32::try_from(*code).unwrap_or(1),
        stdout: field("stdout"),
        stderr: field("stderr"),
    })
}

fn finish(stdout: &str, stderr: &str, code: i32) -> ! {
    // A closed pipe (`| head`) is not an error.
    let _ = std::io::stdout().lock().write_all(stdout.as_bytes());
    let _ = std::io::stdout().flush();
    let _ = std::io::stderr().lock().write_all(stderr.as_bytes());
    std::process::exit(code)
}

/// Run one served verb on the remote and exit with its code.
pub fn run(cfg: Result<Remote, String>, argv: &[String]) -> ! {
    if argv[0] == "hook" {
        hook(cfg.ok(), argv)
    }
    let r = cfg.unwrap_or_else(|e| finish("", &format!("wiki: remote: {e}\n"), 1));
    let body_given = argv
        .iter()
        .any(|a| a == "--body" || a.starts_with("--body="));
    let stdin = (argv[0] == "note" && !body_given).then(|| {
        let mut s = String::new();
        let _ = std::io::stdin().read_to_string(&mut s);
        s
    });
    let cwd = resolve_cwd(&crate::cwd_now());
    let mut argv = resolve_paths(argv);
    if argv[0] == "search" && !crate::semantic_default() {
        // Put the client's default before any explicit options so those still win.
        argv.insert(1, "--no-semantic".into());
    }
    match call(&r, &argv, &cwd, stdin) {
        Ok(a) => finish(&a.stdout, &a.stderr, a.code),
        Err(e) => finish("", &format!("wiki: remote {}: {e}\n", r.url), 1),
    }
}

/// `MEMORY_MARK` in wiki.py: the first words of prompts/agent.md.
const MEMORY_MARK: &str = "Your persistent memory is a wiki of topic pages";

/// `hook`: the input is read here (its `cwd` and Antigravity's transcript are paths on this machine);
/// the server builds the block for that directory. Never fails: on any problem it prints nothing
/// (agy: `{}`) and exits 0, as the local hook does.
fn hook(r: Option<Remote>, argv: &[String]) -> ! {
    let agy = argv.get(1).is_some_and(|f| f == "agy");
    let out = (|| -> Option<String> {
        let r = r?;
        let mut raw = String::new();
        let stdin = std::io::stdin();
        if !stdin.is_terminal() {
            stdin.lock().read_to_string(&mut raw).ok()?;
        }
        let data = if py::strip(&raw).is_empty() {
            V::Obj(Vec::new())
        } else {
            json::loads(&raw)?
        };
        let mut cwd = data.get("cwd");
        if agy
            && !cwd.is_some_and(|c| {
                !matches!(c, V::Scalar | V::Bool(_)) && !matches!(c, V::Str(s) if s.is_empty())
            })
            && let Some(V::Arr(paths)) = data.get("workspacePaths")
            && let Some(first) = paths.first()
        {
            cwd = Some(first);
        }
        let cwd = match cwd.and_then(V::as_str) {
            Some(c) if std::path::Path::new(c).is_dir() => c.to_string(),
            _ => crate::cwd_now(),
        };
        if agy
            && let Some(t) = data.get("transcriptPath").and_then(V::as_str)
            && std::path::Path::new(t).is_file()
        {
            let seen = std::fs::read(t).ok().is_some_and(|b| {
                String::from_utf8_lossy(&b)
                    .lines()
                    .any(|l| l.contains("\"type\":\"USER_INPUT\"") && l.contains(MEMORY_MARK))
            });
            if seen {
                return None;
            }
        }
        let a = call(&r, argv, &resolve_cwd(&cwd), None).ok()?;
        (a.code == 0 && !a.stdout.is_empty()).then_some(a.stdout)
    })();
    match out {
        Some(text) => finish(&text, "", 0),
        None => finish(if agy { "{}\n" } else { "" }, "", 0),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn v(s: &[&str]) -> Vec<String> {
        s.iter().map(|x| x.to_string()).collect()
    }

    #[test]
    fn urls() {
        assert_eq!(
            parse_url("http://192.0.2.10:8793").unwrap(),
            ("192.0.2.10:8793".into(), String::new())
        );
        assert_eq!(
            parse_url("http://wiki-host:8793/wiki/").unwrap(),
            ("wiki-host:8793".into(), "/wiki".into())
        );
        assert!(parse_url("https://wiki-host:8793").is_err());
        assert!(parse_url("http://wiki-host").is_err());
    }

    #[test]
    fn paths_resolve_here() {
        let out = resolve_paths(&v(&[
            "search",
            "x",
            "--cwd",
            "/a/./b/",
            "--project=/c//d",
            "--cwd",
            "-n",
        ]));
        assert_eq!(
            out,
            v(&[
                "search",
                "x",
                "--cwd",
                "/a/b",
                "--project=/c/d",
                "--cwd",
                "-n"
            ])
        );
    }
}
