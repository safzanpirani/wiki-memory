//! `wiki serve-api --listen ADDR:PORT [--token-file PATH]`: the hosted wiki. Clients (`remote.rs`)
//! send one verb's argv with their directory, home and host name; the server runs this same binary
//! on its own store with those as `WIKI_CWD`, `HOME` and `WIKI_HOST`, and answers with the child's
//! stdout, stderr and exit code. So a remote `wiki` prints what a local one would, gated pages
//! included: they show only their trigger everywhere but `wiki read <slug>`.
//!
//! `GET /health` answers without a token; everything else needs `Authorization: Bearer <token>`, the
//! token being the one line of a file only its owner can read. Writes (`note`, `pending`) run one at a
//! time; at most `MAX_BUSY` requests run at once.

use crate::http::{self, Message};
use crate::json::{self, V};
use crate::py::{self, J};
use std::io::Write;
use std::net::{TcpListener, TcpStream};
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

/// The verbs a client may run here; `remote.rs` sends exactly these.
pub const VERBS: [&str; 9] = [
    "context",
    "hook",
    "search",
    "read",
    "index",
    "backlinks",
    "note",
    "notes",
    "pending",
];
const WRITES: [&str; 2] = ["note", "pending"];
const MAX_BUSY: usize = 16;
const MAX_REQUEST: usize = 1 << 20;
const RUN_TIMEOUT: Duration = Duration::from_secs(30);

struct Shared {
    token: Vec<u8>,
    exe: PathBuf,
    wiki: String,
    state: String,
    wiki_py: String,
    config: String,
    /// The server's `WIKI_*` settings (its env file included), passed on to every child.
    settings: Vec<(std::ffi::OsString, std::ffi::OsString)>,
    path: String,
    home: String,
    write: Mutex<()>,
    busy: AtomicUsize,
}

/// `CONFIG/token`
pub fn default_token_file(env: &crate::Env) -> String {
    py::path_str(&env.config.join("token").to_string_lossy())
}

/// The token in `path`: refused when the file is readable by group or others, or is short.
pub fn read_token(path: &str) -> Result<String, String> {
    use std::os::unix::fs::PermissionsExt;
    let meta = std::fs::metadata(path).map_err(|e| format!("token file {path}: {e}"))?;
    if meta.permissions().mode() & 0o077 != 0 {
        return Err(format!(
            "token file {path} is readable by others; run `chmod 600 {path}`"
        ));
    }
    let raw = std::fs::read_to_string(path).map_err(|e| format!("token file {path}: {e}"))?;
    let token = raw.trim().to_string();
    if token.len() < 32 || token.contains(char::is_whitespace) {
        return Err(format!(
            "token file {path} must hold one token of at least 32 characters"
        ));
    }
    Ok(token)
}

/// Equal tokens, in time that depends on the length only.
fn same_token(a: &[u8], b: &[u8]) -> bool {
    a.len() == b.len() && a.iter().zip(b).fold(0u8, |acc, (x, y)| acc | (x ^ y)) == 0
}

pub fn main(env: &crate::Env, args: &[String]) -> i32 {
    let (mut listen, mut token_file) = (None, default_token_file(env));
    let mut i = 0;
    while i < args.len() {
        match (args[i].as_str(), args.get(i + 1)) {
            ("--listen", Some(v)) if !v.is_empty() => listen = Some(v.clone()),
            ("--token-file", Some(v)) if !v.is_empty() => token_file = py::expanduser(v),
            _ => {
                eprintln!(
                    "usage: wiki serve-api --listen ADDR:PORT [--token-file PATH] (default {})",
                    default_token_file(env)
                );
                return 2;
            }
        }
        i += 2;
    }
    let Some(listen) = listen else {
        eprintln!("wiki serve-api: --listen ADDR:PORT is required (a Tailscale address)");
        return 2;
    };
    let token = match read_token(&token_file) {
        Ok(t) => t,
        Err(e) => {
            eprintln!("wiki serve-api: {e}");
            return 2;
        }
    };
    if !env.wiki.join(".git").exists() {
        eprintln!("wiki serve-api: no wiki at {}", env.wiki_str);
        return 2;
    }
    // Resolved once: after the binary is replaced, /proc/self/exe names a deleted file.
    let exe = match std::env::current_exe().and_then(std::fs::canonicalize) {
        Ok(p) => p,
        Err(e) => {
            eprintln!("wiki serve-api: cannot find this binary: {e}");
            return 1;
        }
    };
    let state = std::env::var("WIKI_STATE")
        .ok()
        .filter(|v| !v.is_empty())
        .unwrap_or_else(|| format!("{}/.local/share/wiki-memory/state", env.home));
    let shared = Arc::new(Shared {
        token: token.into_bytes(),
        exe,
        wiki: env.wiki_str.clone(),
        state: py::path_str(&py::expanduser(&state)),
        wiki_py: env.code.join("wiki.py").to_string_lossy().into_owned(),
        config: env.config.to_string_lossy().into_owned(),
        settings: std::env::vars_os()
            .filter(|(k, _)| k.to_str().is_some_and(|k| k.starts_with("WIKI_")))
            .collect(),
        path: std::env::var("PATH").unwrap_or_else(|_| "/usr/local/bin:/usr/bin:/bin".into()),
        home: env.home.clone(),
        write: Mutex::new(()),
        busy: AtomicUsize::new(0),
    });
    let listener = match TcpListener::bind(&listen) {
        Ok(l) => l,
        Err(e) => {
            eprintln!("wiki serve-api: cannot listen on {listen}: {e}");
            return 1;
        }
    };
    let local = listener
        .local_addr()
        .map_or(listen.clone(), |a| a.to_string());
    eprintln!("wiki serve-api: listening on {local}, wiki {}", shared.wiki);
    for stream in listener.incoming() {
        let Ok(stream) = stream else { continue };
        let shared = Arc::clone(&shared);
        std::thread::spawn(move || handle(&shared, stream));
    }
    0
}

struct Reply {
    status: u16,
    body: Vec<u8>,
    json: bool,
    label: String,
}

fn text(status: u16, msg: &str, label: &str) -> Reply {
    Reply {
        status,
        body: format!("{msg}\n").into_bytes(),
        json: false,
        label: label.into(),
    }
}

fn handle(sh: &Shared, mut s: TcpStream) {
    let t0 = Instant::now();
    let peer = s
        .peer_addr()
        .map(|a| a.ip().to_string())
        .unwrap_or_default();
    let _ = s.set_read_timeout(Some(Duration::from_secs(10)));
    let _ = s.set_write_timeout(Some(Duration::from_secs(30)));
    let reply = match http::read_message(&mut s, MAX_REQUEST, false) {
        Ok(req) => respond(sh, &req),
        Err(e) => text(400, &e, "-"),
    };
    let reason = match reply.status {
        200 => "OK",
        400 => "Bad Request",
        401 => "Unauthorized",
        404 => "Not Found",
        405 => "Method Not Allowed",
        503 => "Service Unavailable",
        504 => "Gateway Timeout",
        _ => "Internal Server Error",
    };
    let mut headers = vec![(
        "Content-Type",
        if reply.json {
            "application/json"
        } else {
            "text/plain; charset=utf-8"
        },
    )];
    if reply.status == 401 {
        headers.push(("WWW-Authenticate", "Bearer"));
    }
    let _ = http::write_message(
        &mut s,
        &format!("HTTP/1.1 {} {reason}", reply.status),
        &headers,
        &reply.body,
    );
    // Never the token, argv or bodies: a note's title or a search term can be private.
    eprintln!(
        "{peer} {} {} {}ms",
        reply.label,
        reply.status,
        t0.elapsed().as_millis()
    );
    let _ = std::io::stderr().flush();
}

fn respond(sh: &Shared, req: &Message) -> Reply {
    let mut parts = req.start.split(' ');
    let (method, target) = (
        parts.next().unwrap_or_default(),
        parts.next().unwrap_or_default(),
    );
    if (method, target) == ("GET", "/health") {
        return text(200, "ok", "health");
    }
    let authorized = req
        .header("authorization")
        .and_then(|v| v.strip_prefix("Bearer "))
        .is_some_and(|t| same_token(t.trim().as_bytes(), &sh.token));
    if !authorized {
        return text(401, "unauthorized", "-");
    }
    match (method, target) {
        ("POST", "/v1/run") => run(sh, &req.body),
        (_, "/v1/run") => text(405, "POST only", "-"),
        _ => text(404, "not found", "-"),
    }
}

/// An absolute path without control characters, as `HOME` or `WIKI_CWD` for the child.
fn plain_path(p: &str) -> bool {
    p.starts_with('/') && p.len() < 4096 && !p.chars().any(char::is_control)
}

fn run(sh: &Shared, body: &[u8]) -> Reply {
    let Ok(raw) = std::str::from_utf8(body) else {
        return text(400, "body is not UTF-8", "-");
    };
    let Some(doc) = json::loads(raw) else {
        return text(400, "body is not JSON", "-");
    };
    let field = |k: &str| doc.get(k).and_then(V::as_str);
    let argv: Option<Vec<String>> = match doc.get("argv") {
        Some(V::Arr(items)) if !items.is_empty() => items
            .iter()
            .map(|v| v.as_str().filter(|s| !s.contains('\0')).map(String::from))
            .collect(),
        _ => None,
    };
    let Some(argv) = argv else {
        return text(400, "argv must be a non-empty list of strings", "-");
    };
    let verb = argv[0].clone();
    if !VERBS.contains(&verb.as_str()) {
        return text(400, &format!("verb {verb:?} is not served here"), "-");
    }
    let (Some(cwd), Some(home), Some(host)) = (field("cwd"), field("home"), field("host")) else {
        return text(400, "cwd, home and host are required", &verb);
    };
    let host_ok = !host.is_empty()
        && host.len() <= 253
        && host
            .chars()
            .all(|c| c.is_ascii_alphanumeric() || c == '-' || c == '.');
    if !plain_path(cwd) || !plain_path(home) || !host_ok {
        return text(
            400,
            "cwd and home must be absolute paths; host a host name",
            &verb,
        );
    }
    let stdin = match doc.get("stdin") {
        None | Some(V::Scalar | V::Bool(_)) => None,
        Some(V::Str(s)) => Some(s.to_string()),
        Some(_) => return text(400, "stdin must be a string or null", &verb),
    };
    if sh.busy.fetch_add(1, Ordering::SeqCst) >= MAX_BUSY {
        sh.busy.fetch_sub(1, Ordering::SeqCst);
        return text(503, "busy", &verb);
    }
    let _write = WRITES
        .contains(&verb.as_str())
        .then(|| sh.write.lock().unwrap_or_else(|e| e.into_inner()));
    let result = spawn(sh, &argv, cwd, home, host, stdin);
    sh.busy.fetch_sub(1, Ordering::SeqCst);
    match result {
        Ok((code, out, err)) => Reply {
            status: 200,
            body: py::dumps_ascii(&J::Obj(vec![
                ("code", J::Int(code.into())),
                ("stdout", J::Str(String::from_utf8_lossy(&out).into_owned())),
                ("stderr", J::Str(String::from_utf8_lossy(&err).into_owned())),
            ]))
            .into_bytes(),
            json: true,
            label: verb,
        },
        Err((status, msg)) => text(status, &msg, &verb),
    }
}

type Run = Result<(i32, Vec<u8>, Vec<u8>), (u16, String)>;

/// This binary, in local mode on the store, as the client would run it at home.
fn spawn(
    sh: &Shared,
    argv: &[String],
    cwd: &str,
    home: &str,
    host: &str,
    stdin: Option<String>,
) -> Run {
    let mut cmd = Command::new(&sh.exe);
    // The server's settings first (a `~` in them means the client's home, as at the client), then
    // what this request fixes. `WIKI_CONFIG` keeps the child off any env file under the client's home.
    cmd.args(argv)
        .env_clear()
        .envs(sh.settings.iter().map(|(k, v)| (k, v)))
        .env("PATH", &sh.path)
        .env("HOME", home)
        // `note --page` commits in the server's repo. Git must use the server's identity.
        .env(
            "GIT_CONFIG_GLOBAL",
            std::env::var_os("GIT_CONFIG_GLOBAL")
                .unwrap_or_else(|| Path::new(&sh.home).join(".gitconfig").into_os_string()),
        )
        .env("WIKI_CONFIG", &sh.config)
        .env("WIKI_HOME", &sh.wiki)
        .env("WIKI_STATE", &sh.state)
        .env("WIKI_PY", &sh.wiki_py)
        .env("WIKI_CWD", cwd)
        .env("WIKI_HOST", host)
        // dejavu's index and key live under the server's home, not the client's
        .env("WIKI_DEJAVU_HOME", &sh.home)
        .env("WIKI_REMOTE_URL", "")
        .env("LC_ALL", "C.UTF-8")
        .env("PYTHONUTF8", "1")
        .env("PYTHONDONTWRITEBYTECODE", "1")
        .current_dir(Path::new("/"))
        .stdin(if stdin.is_some() {
            Stdio::piped()
        } else {
            Stdio::null()
        })
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());
    if let Ok(tz) = std::env::var("TZ") {
        cmd.env("TZ", tz);
    }
    let mut child = cmd
        .spawn()
        .map_err(|e| (500, format!("cannot run {}: {e}", sh.exe.display())))?;
    let feed = child.stdin.take().zip(stdin).map(|(mut pipe, text)| {
        std::thread::spawn(move || {
            let _ = pipe.write_all(text.as_bytes());
        })
    });
    let drain = |r: Option<Box<dyn std::io::Read + Send>>| {
        std::thread::spawn(move || {
            let mut buf = Vec::new();
            if let Some(mut r) = r {
                let _ = r.read_to_end(&mut buf);
            }
            buf
        })
    };
    let out = drain(child.stdout.take().map(|p| Box::new(p) as _));
    let err = drain(child.stderr.take().map(|p| Box::new(p) as _));
    let deadline = Instant::now() + RUN_TIMEOUT;
    let status = loop {
        match child.try_wait() {
            Ok(Some(st)) => break st,
            Ok(None) if Instant::now() < deadline => std::thread::sleep(Duration::from_millis(2)),
            Ok(None) => {
                let _ = child.kill();
                let _ = child.wait();
                return Err((504, format!("{} timed out", argv[0])));
            }
            Err(e) => return Err((500, e.to_string())),
        }
    };
    if let Some(f) = feed {
        let _ = f.join();
    }
    let out = out.join().unwrap_or_default();
    let err = err.join().unwrap_or_default();
    Ok((status.code().unwrap_or(1), out, err))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn token_compare() {
        assert!(same_token(b"abc", b"abc"));
        assert!(!same_token(b"abc", b"abd"));
        assert!(!same_token(b"abc", b"abcd"));
    }
}
