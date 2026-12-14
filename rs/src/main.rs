//! `wiki`: the read path of wiki-memory in Rust. `search`, `read`, `context`, `hook`, `index` and
//! `backlinks` run natively and print what `wiki.py` prints, byte for byte, with the same exit codes.
//! Every other verb, `--help`, and any argument shape this parser is not sure of (abbreviated flags,
//! `-n5`, `--`, usage errors argparse reports) execs `python3 wiki.py` with the same argv, so the
//! Python stays authoritative for everything not ported. Exit codes: 0 ok, 1 no search hits or failed,
//! 2 usage (as wiki.py). `serve-api` runs the hosted wiki (`api.rs`); with a remote configured, the
//! verbs it serves go there instead (`remote.rs`). `mcp` is a read-only MCP server on stdio (`mcp.rs`).

mod api;
mod context;
mod http;
mod json;
mod mcp;
mod page;
mod py;
mod remote;

use json::V;
use page::{Page, link_target};
use py::J;
use std::collections::HashMap;
use std::io::{IsTerminal, Read, Write};
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::time::{Duration, Instant};

/// Paths and settings wiki.py derives from the environment at import time.
pub struct Env {
    pub wiki: PathBuf,
    pub wiki_str: String,
    /// `str(Path.home())`
    pub home: String,
    /// `CONFIG`: `WIKI_CONFIG`, else ~/.config/wiki-memory
    pub config: PathBuf,
    file_keys: Vec<String>,
    /// `UMBRELLA`: the home directory plus every `WIKI_UMBRELLA` entry
    pub umbrella: Vec<String>,
    pub code: PathBuf,
}

/// `_path(var, default)`: the variable when set and non-empty, else the default, `~` expanded.
fn setting_path(var: &str, default: String) -> String {
    let raw = std::env::var(var)
        .ok()
        .filter(|v| !v.is_empty())
        .unwrap_or(default);
    py::expanduser(&raw)
}

/// `_dirs(var)`: the variable's `os.pathsep`-separated entries, `~` expanded, trailing `/` dropped.
fn setting_dirs(var: &str) -> Vec<String> {
    std::env::var(var)
        .unwrap_or_default()
        .split(':')
        .filter(|d| !py::strip(d).is_empty())
        .map(|d| py::expanduser(d).trim_end_matches('/').to_string())
        .collect()
}

/// `_load_env_file()`: the `WIKI_*` lines of `CONFIG/env` become environment variables the real
/// environment does not already hold, so this process and every child see what wiki.py sees.
fn load_env_file(config: &Path) -> Vec<String> {
    let mut keys = Vec::new();
    let Ok(text) = py::read_text(&config.join("env"), false) else {
        return keys;
    };
    for line in py::splitlines(&text) {
        let Some((key, value)) = py::strip(line).split_once('=') else {
            continue;
        };
        if !key.starts_with("WIKI_") {
            continue;
        }
        let mut value = py::strip(value);
        let b = value.as_bytes();
        if b.len() >= 2 && b[0] == b[b.len() - 1] && (b[0] == b'\'' || b[0] == b'"') {
            value = &value[1..value.len() - 1];
        }
        let key = py::strip(key);
        if !key.contains('\0') && !value.contains('\0') && std::env::var_os(key).is_none() {
            // SAFETY: called from `main` before any thread is spawned, so nothing reads the
            // environment concurrently.
            unsafe { std::env::set_var(key, value) };
            keys.push(key.to_string());
        }
    }
    keys
}

impl Env {
    fn new() -> Env {
        let home = py::home();
        let h = py::path_str(&home);
        let config = PathBuf::from(py::path_str(&setting_path(
            "WIKI_CONFIG",
            format!("{h}/.config/wiki-memory"),
        )));
        let file_keys = load_env_file(&config);
        let wiki_str = py::path_str(&setting_path(
            "WIKI_HOME",
            format!("{h}/.local/share/wiki-memory/wiki"),
        ));
        let mut umbrella = vec![h.clone()];
        for d in setting_dirs("WIKI_UMBRELLA") {
            if !umbrella.contains(&d) {
                umbrella.push(d);
            }
        }
        Env {
            wiki: PathBuf::from(&wiki_str),
            wiki_str,
            code: code_dir(&h),
            home: h,
            config,
            file_keys,
            umbrella,
        }
    }
}

/// The wiki-memory checkout: `WIKI_PY`'s directory, else the nearest ancestor of this binary holding
/// wiki.py (a build under rs/target), else ~/.local/share/wiki-memory/src (where install.sh clones it).
fn code_dir(home: &str) -> PathBuf {
    if let Ok(p) = std::env::var("WIKI_PY")
        && !p.is_empty()
    {
        let p = PathBuf::from(p);
        return std::fs::canonicalize(&p)
            .unwrap_or(p)
            .parent()
            .map(PathBuf::from)
            .unwrap_or_default();
    }
    if let Ok(exe) = std::env::current_exe().and_then(std::fs::canonicalize) {
        for dir in exe.ancestors().skip(1) {
            if dir.join("wiki.py").is_file() {
                return dir.to_path_buf();
            }
        }
    }
    let d = PathBuf::from(format!("{home}/.local/share/wiki-memory/src"));
    std::fs::canonicalize(&d).unwrap_or(d)
}

/// Replace this process with `python3 wiki.py <argv>`.
fn fallback(env: &Env, argv: &[String]) -> ! {
    use std::os::unix::process::CommandExt;
    let mut cmd = Command::new("python3");
    // Let wiki.py distinguish file settings from real environment overrides in `wiki config`.
    for key in &env.file_keys {
        cmd.env_remove(key);
    }
    let err = cmd.arg(env.code.join("wiki.py")).args(argv).exec();
    eprintln!(
        "wiki: cannot run python3 {}: {err}",
        env.code.join("wiki.py").display()
    );
    std::process::exit(1);
}

#[derive(Default)]
struct Args {
    json: bool,
    cwd: Option<String>,
    gated: bool,
    ungated_only: bool,
    semantic: Option<bool>,
    n: Option<i64>,
    read: Option<i64>,
    budget: Option<i64>,
    instructions: bool,
    pos: Vec<String>,
}

/// An ASCII `-?\d+` that fits an i64, as `int()` reads it.
fn int_arg(s: &str) -> Option<i64> {
    let digits = s.strip_prefix('-').unwrap_or(s);
    if digits.is_empty() || !digits.bytes().all(|b| b.is_ascii_digit()) {
        return None;
    }
    s.parse().ok()
}

/// A value argparse would take for an option: anything but a flag-like token (negative numbers pass).
fn value_ok(s: &str) -> bool {
    !s.starts_with('-') || int_arg(s).is_some()
}

/// Python's `re.fullmatch(r"-?\d+", s)` decides whether `--read` takes the next token; None means a
/// non-ASCII digit, which this port leaves to wiki.py.
fn digits_like(s: &str) -> Option<bool> {
    let d = s.strip_prefix('-').unwrap_or(s);
    if d.is_empty() {
        return Some(false);
    }
    if d.bytes().all(|b| b.is_ascii_digit()) {
        return Some(true);
    }
    if d.chars().all(|c| c.is_numeric()) {
        None
    } else {
        Some(false)
    }
}

/// `hoist_search_read`: `--read`, `--read N`, `--read=N` move to the end as `--read=N`.
fn hoist_read(rest: &[String]) -> Option<(Vec<String>, Option<String>)> {
    let (mut out, mut spec, mut i) = (Vec::new(), None, 0);
    while i < rest.len() {
        let a = &rest[i];
        if a == "--" {
            return None;
        }
        if let Some(v) = a.strip_prefix("--read=") {
            spec = Some(v.to_string());
        } else if a == "--read" {
            let nxt = rest.get(i + 1).map(String::as_str).unwrap_or("");
            if digits_like(nxt)? {
                spec = Some(nxt.to_string());
                i += 1;
            } else {
                spec = Some("1".into());
            }
        } else {
            out.push(a.clone());
        }
        i += 1;
    }
    Some((out, spec))
}

/// Parse a verb's arguments the way argparse would, or None when the shape is not one this port is
/// sure argparse accepts the same way (then wiki.py parses it).
fn parse(verb: &str, rest: &[String]) -> Option<Args> {
    let mut a = Args::default();
    let (toks, read_spec) = if verb == "search" {
        hoist_read(rest)?
    } else {
        (rest.to_vec(), None)
    };
    if let Some(spec) = read_spec {
        let n = int_arg(&spec)?;
        if n < 1 {
            return None;
        }
        a.read = Some(n);
    }
    let takes = |opt: &str| -> bool {
        match opt {
            "--cwd" => matches!(verb, "search" | "index" | "context"),
            "--budget-chars" => verb == "context",
            "-n" => verb == "search",
            _ => false,
        }
    };
    let (mut runs, mut last_pos) = (0, false);
    let mut i = 0;
    while i < toks.len() {
        let t = &toks[i];
        i += 1;
        if !t.starts_with('-') {
            if !last_pos {
                runs += 1;
            }
            last_pos = true;
            a.pos.push(t.clone());
            continue;
        }
        last_pos = false;
        let (opt, inline) = match t.split_once('=') {
            Some((o, v)) if o.starts_with("--") => (o, Some(v.to_string())),
            _ => (t.as_str(), None),
        };
        match opt {
            "--json" if inline.is_none() => a.json = true,
            "--gated" if inline.is_none() && verb == "search" => a.gated = true,
            "--ungated-only" if inline.is_none() && matches!(verb, "read" | "backlinks") => {
                a.ungated_only = true;
            }
            "--semantic" if inline.is_none() && verb == "search" => a.semantic = Some(true),
            "--no-semantic" if inline.is_none() && verb == "search" => a.semantic = Some(false),
            "--instructions" if inline.is_none() && verb == "context" => a.instructions = true,
            o if takes(o) => {
                let v = match inline {
                    Some(v) => v,
                    None => {
                        let v = toks.get(i)?;
                        if !value_ok(v) {
                            return None;
                        }
                        i += 1;
                        v.clone()
                    }
                };
                match o {
                    "--cwd" => a.cwd = Some(v),
                    "--budget-chars" => a.budget = Some(int_arg(&v)?),
                    _ => a.n = Some(int_arg(&v)?),
                }
            }
            _ => return None,
        }
    }
    let ok = match verb {
        "search" | "read" => runs == 1,
        "backlinks" => a.pos.len() == 1,
        "hook" => {
            a.pos.len() == 1 && matches!(a.pos[0].as_str(), "claude" | "droid" | "codex" | "text")
        }
        _ => a.pos.is_empty(),
    };
    ok.then_some(a)
}

struct Out {
    text: String,
    code: i32,
}

fn emit(args: &Args, data: J, text: String, code: i32) -> Out {
    Out {
        text: if args.json {
            py::dumps_pretty(&data)
        } else {
            text
        },
        code,
    }
}

fn usage(args: &Args, msg: String) -> Out {
    emit(
        args,
        J::Obj(vec![("error", J::Str(msg.clone()))]),
        format!("wiki: {msg}"),
        2,
    )
}

fn ensure_repo(env: &Env, args: &Args) -> Result<(), Out> {
    if env.wiki.join(".git").exists() {
        Ok(())
    } else {
        Err(usage(
            args,
            format!("no wiki at {}; run `wiki init`", env.wiki_str),
        ))
    }
}

/// The directory the CLI acts for: `WIKI_CWD` (the hosted API sets it to its client's directory), else ours.
pub(crate) fn cwd_now() -> String {
    if let Ok(d) = std::env::var("WIKI_CWD")
        && !d.is_empty()
    {
        return d;
    }
    std::env::current_dir()
        .map(|d| d.to_string_lossy().into_owned())
        .unwrap_or_default()
}

fn find<'a>(pages: &'a [Page], slug: &str) -> Option<&'a Page> {
    pages.iter().find(|p| p.slug == slug)
}

/// `page_text(sel)`
fn page_text(sel: &[&Page]) -> String {
    sel.iter()
        .map(|p| {
            let g = p.gated();
            let gate = if g.is_empty() {
                String::new()
            } else {
                format!("<!-- GATED: DO NOT READ UNLESS {g} -->\n")
            };
            format!(
                "{gate}<!-- pages/{}.md -->\n{}",
                p.slug,
                py::rstrip(p.text())
            )
        })
        .collect::<Vec<_>>()
        .join("\n\n")
}

fn cmd_read(env: &Env, args: &Args) -> Result<Out, Out> {
    ensure_repo(env, args)?;
    let mut pages = page::load_named(
        &env.wiki,
        &args.pos.iter().map(|s| link_target(s)).collect::<Vec<_>>(),
    );
    if args.ungated_only {
        pages.retain(|p| p.gated().is_empty());
    }
    let missing: Vec<&str> = args
        .pos
        .iter()
        .filter(|s| find(&pages, &link_target(s)).is_none())
        .map(String::as_str)
        .collect();
    if !missing.is_empty() {
        return Err(usage(args, format!("no such page: {}", missing.join(", "))));
    }
    let sel: Vec<&Page> = args
        .pos
        .iter()
        .filter_map(|s| find(&pages, &link_target(s)))
        .collect();
    Ok(emit(
        args,
        J::Arr(sel.iter().map(|p| p.json()).collect()),
        page_text(&sel),
        0,
    ))
}

struct Hit<'a> {
    page: &'a Page,
    kind: String,
    matched: i64,
    exact: i64,
    identity: bool,
    phrase_hit: bool,
    score: i64,
    summary: String,
    snippet: String,
    gated: String,
    semantic_rank: Option<i64>,
}

fn search_strength(text: &str, term: &str) -> i64 {
    let path_or_flag = term.contains('/') || term.starts_with('-') || term.contains(" --");
    let word =
        |c: char| c.is_alphanumeric() || c == '_' || path_or_flag && matches!(c, '-' | '.' | '/');
    let mut strength = 0;
    let mut offset = 0;
    let Some(first) = term.chars().next() else {
        return 0;
    };
    while let Some(found) = text[offset..].find(term) {
        let pos = offset + found;
        let end = pos + term.len();
        if !text[..pos].chars().next_back().is_some_and(word)
            && !text[end..].chars().next().is_some_and(word)
        {
            return 2;
        }
        strength = 1;
        offset = pos + first.len_utf8();
    }
    strength
}

fn search_snippet(page: &Page, terms: &[String], phrase: &str) -> Option<String> {
    let mut best = (false, 0, 0);
    let mut snippet = None;
    for line in py::splitlines(page.body()) {
        let lower = line.to_lowercase();
        let (mut exact, mut matched) = (0, 0);
        for term in terms {
            let strength = search_strength(&lower, term);
            exact += (strength == 2) as i64;
            matched += (strength > 0) as i64;
        }
        let rank = (search_strength(&lower, phrase) == 2, exact, matched);
        if rank > best {
            best = rank;
            snippet = Some(line);
        }
    }
    snippet.map(|line| py::take(&py::squash(line), 180).to_string())
}

const RRF_K: f64 = 60.0;
const SEARCH_STOP: &[&str] = &[
    "a", "an", "and", "are", "as", "at", "be", "been", "but", "by", "can", "could", "did", "do",
    "does", "for", "from", "has", "have", "how", "i", "if", "in", "into", "is", "it", "its", "of",
    "on", "or", "our", "should", "so", "than", "that", "the", "their", "them", "then", "there",
    "these", "they", "this", "to", "was", "we", "were", "what", "when", "where", "which", "who",
    "why", "will", "with", "would", "you", "your", "about", "after", "any", "all", "also",
    "between", "both", "each", "few", "more", "most", "other", "over", "same", "some", "such",
    "through", "under", "until", "up", "very", "via",
];

fn search_terms(terms: &[String]) -> Vec<String> {
    let mut clean = Vec::new();
    for raw in terms {
        let t = py::strip(raw).to_lowercase();
        let t = t
            .trim_matches(['"', '\''])
            .trim_end_matches(['?', '!', ',', ';'])
            .trim_matches(['"', '\'']);
        if !t.is_empty() && !clean.iter().any(|x: &String| x == t) {
            clean.push(t.to_string());
        }
    }
    let kept: Vec<String> = clean
        .iter()
        .filter(|t| {
            let w: String = t
                .chars()
                .filter(|c| c.is_alphanumeric() || *c == '_')
                .collect();
            w.chars().count() >= 2 && !SEARCH_STOP.contains(&w.as_str())
        })
        .cloned()
        .collect();
    if kept.is_empty() { clean } else { kept }
}

fn semantic_default() -> bool {
    std::env::var("WIKI_SEMANTIC").map_or(true, |v| v != "0")
}

fn find_in_path(name: &str) -> Option<String> {
    use std::os::unix::fs::PermissionsExt;
    let path_var = std::env::var_os("PATH")?;
    for dir in std::env::split_paths(&path_var) {
        let cand = dir.join(name);
        if let Ok(meta) = std::fs::metadata(&cand)
            && meta.is_file()
            && meta.permissions().mode() & 0o111 != 0
        {
            return Some(cand.to_string_lossy().into_owned());
        }
    }
    None
}

fn dejavu_search(query: &str, k: usize) -> Result<Vec<String>, String> {
    let dj_home = std::env::var("WIKI_DEJAVU_HOME")
        .ok()
        .filter(|v| !v.is_empty())
        .unwrap_or_else(py::home);
    let exe = std::env::var("WIKI_DEJAVU")
        .ok()
        .filter(|v| !v.is_empty())
        .or_else(|| find_in_path("dejavu"))
        .unwrap_or_else(|| format!("{dj_home}/.local/bin/dejavu"));
    let timeout_secs = std::env::var("WIKI_SEMANTIC_TIMEOUT")
        .ok()
        .and_then(|v| v.parse::<f64>().ok())
        .filter(|v| *v > 0.0 && *v <= 3600.0)
        .unwrap_or(10.0);
    let mut child = Command::new(&exe)
        .args([
            "memory",
            "search",
            "--json",
            "-n",
            &k.to_string(),
            "-q",
            "--",
            query,
        ])
        .env("HOME", &dj_home)
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .spawn()
        .map_err(|_| "dejavu: could not run".to_string())?;
    let (tx, rx) = std::sync::mpsc::channel();
    let mut stdout = child.stdout.take().expect("piped stdout");
    std::thread::spawn(move || {
        let mut buf = Vec::new();
        let _ = tx.send(stdout.read_to_end(&mut buf).map(|_| buf));
    });
    let deadline = Instant::now() + Duration::from_secs_f64(timeout_secs);
    let status = loop {
        match child.try_wait() {
            Ok(Some(st)) => break st,
            Ok(None) if Instant::now() < deadline => std::thread::sleep(Duration::from_millis(5)),
            Ok(None) => {
                let _ = child.kill();
                let _ = child.wait();
                return Err("dejavu: timed out".into());
            }
            Err(_) => {
                let _ = child.kill();
                let _ = child.wait();
                return Err("dejavu: could not run".into());
            }
        }
    };
    let code = status.code().unwrap_or(1);
    if code != 0 {
        return Err(format!("dejavu exited {code}"));
    }
    let stdout = match rx.recv_timeout(deadline.saturating_duration_since(Instant::now())) {
        Ok(Ok(buf)) => buf,
        Ok(Err(_)) => return Err("dejavu: could not run".into()),
        Err(_) => return Err("dejavu: timed out".into()),
    };
    let Some(V::Arr(items)) = std::str::from_utf8(&stdout).ok().and_then(json::loads) else {
        return Err("dejavu: invalid JSON".into());
    };
    let mut slugs = Vec::new();
    for item in items {
        if item.get("source").and_then(V::as_str) != Some("wiki") {
            continue;
        }
        let Some(name) = item.get("name").and_then(V::as_str) else {
            continue;
        };
        let stem = Path::new(name)
            .file_stem()
            .map(|s| s.to_string_lossy().into_owned())
            .unwrap_or_default();
        if !stem.is_empty() && !slugs.iter().any(|x| x == &stem) {
            slugs.push(stem);
        }
    }
    Ok(slugs)
}

fn fuse_semantic<'a>(
    env: &Env,
    pages: &'a [Page],
    mut hits: Vec<Hit<'a>>,
    raw_query: &str,
    cwd: Option<&str>,
    k: usize,
    warnings: &mut Option<&mut Vec<String>>,
) -> (Vec<Hit<'a>>, bool) {
    let sem = match dejavu_search(raw_query, k * 2) {
        Ok(s) => s,
        Err(e) => {
            if let Some(w) = warnings.as_mut() {
                w.push(format!(
                    "semantic search unavailable ({e}); keyword ranking only"
                ));
            }
            return (hits, false);
        }
    };
    let by_slug: HashMap<&str, &'a Page> = pages.iter().map(|p| (p.slug.as_str(), p)).collect();
    let sem: Vec<String> = sem
        .into_iter()
        .filter(|s| {
            by_slug
                .get(s.as_str())
                .is_some_and(|p| p.gated().is_empty() && context::in_scope(env, p, cwd))
        })
        .collect();
    let kw_rank: HashMap<String, usize> = hits
        .iter()
        .enumerate()
        .map(|(i, h)| (h.page.slug.clone(), i + 1))
        .collect();
    let sem_rank: HashMap<String, usize> = sem
        .iter()
        .enumerate()
        .map(|(i, s)| (s.clone(), i + 1))
        .collect();
    for s in &sem {
        if !kw_rank.contains_key(s)
            && let Some(&p) = by_slug.get(s.as_str())
        {
            hits.push(Hit {
                page: p,
                kind: p.kind(),
                matched: 0,
                exact: 0,
                identity: false,
                phrase_hit: false,
                score: 0,
                summary: p.summary(),
                snippet: String::new(),
                gated: String::new(),
                semantic_rank: None,
            });
        }
    }
    for hit in &mut hits {
        hit.semantic_rank = sem_rank.get(&hit.page.slug).map(|&r| r as i64);
    }
    let fused_score = |slug: &str| -> f64 {
        let mut total = 0.0;
        if let Some(&r) = kw_rank.get(slug) {
            total += 1.0 / (RRF_K + r as f64);
        }
        if let Some(&r) = sem_rank.get(slug) {
            total += 1.0 / (RRF_K + r as f64);
        }
        total
    };
    hits.sort_by(|a, b| {
        fused_score(&b.page.slug)
            .total_cmp(&fused_score(&a.page.slug))
            .then_with(|| {
                kw_rank
                    .get(&a.page.slug)
                    .copied()
                    .unwrap_or(usize::MAX)
                    .cmp(&kw_rank.get(&b.page.slug).copied().unwrap_or(usize::MAX))
            })
            .then_with(|| a.page.slug.cmp(&b.page.slug))
    });
    (hits, true)
}

fn search<'a>(
    env: &Env,
    pages: &'a [Page],
    raw_terms: &[String],
    cwd: Option<&str>,
    gated: bool,
    limit: i64,
    semantic: Option<bool>,
) -> (Vec<Hit<'a>>, bool, Vec<String>) {
    let raw_query = py::squash(&raw_terms.join(" ").to_lowercase());
    let terms = search_terms(raw_terms);
    if terms.is_empty() {
        return (Vec::new(), false, Vec::new());
    }
    let phrase = terms.join(" ");
    let slug_phrase = py::squash(&phrase).replace(' ', "-");
    let score_page = |p: &'a Page| -> Option<Hit<'a>> {
        let g = p.gated();
        if (!g.is_empty() && !gated) || !context::in_scope(env, p, cwd) {
            return None;
        }
        let (title, summary, body) = (
            p.title().to_lowercase(),
            p.summary().to_lowercase(),
            p.body().to_lowercase(),
        );
        let tags = p.tags().join(" ");
        let fields = [
            title.as_str(),
            summary.as_str(),
            tags.as_str(),
            &p.slug,
            body.as_str(),
        ];
        let (mut matched, mut exact, mut score) = (0i64, 0i64, 0i64);
        for t in &terms {
            let c = 10 * title.matches(t.as_str()).count() as i64
                + 6 * summary.matches(t.as_str()).count() as i64
                + 5 * tags.contains(t.as_str()) as i64
                + 4 * p.slug.contains(t.as_str()) as i64
                + body.matches(t.as_str()).take(12).count() as i64;
            matched += (c > 0) as i64;
            exact += (c > 0 && fields.iter().any(|field| search_strength(field, t) == 2)) as i64;
            score += c;
        }
        if matched == 0 {
            return None;
        }
        let phrase_hit = terms.len() > 1
            && [&title, &summary, &body]
                .iter()
                .any(|field| search_strength(field, &phrase) == 2);
        if phrase_hit {
            score += 15;
        }
        let summary = if g.is_empty() {
            p.summary()
        } else {
            format!("DO NOT READ UNLESS {g}")
        };
        Some(Hit {
            page: p,
            kind: p.kind(),
            matched,
            score,
            exact,
            identity: title == phrase || p.slug == slug_phrase,
            phrase_hit,
            summary,
            snippet: String::new(),
            gated: g,
            semantic_rank: None,
        })
    };
    let refs: Vec<&'a Page> = pages.iter().collect();
    let mut hits: Vec<Hit<'a>> = page::par_map(&refs, |p| score_page(p))
        .into_iter()
        .flatten()
        .collect();
    hits.sort_by(|a, b| {
        b.identity
            .cmp(&a.identity)
            .then(b.exact.cmp(&a.exact))
            .then(b.phrase_hit.cmp(&a.phrase_hit))
            .then(b.score.cmp(&a.score))
            .then(b.matched.cmp(&a.matched))
            .then_with(|| a.page.slug.cmp(&b.page.slug))
    });
    let mut warnings = Vec::new();
    let mut fused = false;
    let want_semantic = semantic.unwrap_or_else(semantic_default);
    if want_semantic && gated {
        if semantic == Some(true) {
            warnings.push("semantic search skipped with --gated; keyword ranking only".into());
        }
    } else if want_semantic {
        let mut warn_opt = if semantic == Some(true) {
            Some(&mut warnings)
        } else {
            None
        };
        let (new_hits, did_fuse) = fuse_semantic(
            env,
            pages,
            hits,
            &raw_query,
            cwd,
            limit.max(10) as usize,
            &mut warn_opt,
        );
        hits = new_hits;
        fused = did_fuse;
    }
    // hits[:limit], Python slicing
    let n = hits.len() as i64;
    let end = if limit < 0 {
        (n + limit).max(0)
    } else {
        limit.min(n)
    };
    hits.truncate(end as usize);
    for hit in &mut hits {
        hit.snippet = if hit.gated.is_empty() {
            search_snippet(hit.page, &terms, &phrase).unwrap_or_else(|| hit.summary.clone())
        } else {
            hit.summary.clone()
        };
    }
    (hits, fused, warnings)
}

fn cmd_search(env: &Env, args: &Args) -> Result<Out, Out> {
    ensure_repo(env, args)?;
    let cwd = args.cwd.as_deref().map(context::resolve_cwd);
    let pages = page::load_pages(&env.wiki, true);
    let (hits, fused, warnings) = search(
        env,
        &pages,
        &args.pos,
        cwd.as_deref(),
        args.gated,
        args.n.unwrap_or(15),
        args.semantic,
    );
    let mut listing = if hits.is_empty() {
        "no hits".to_string()
    } else {
        hits.iter()
            .map(|h| {
                let sem = h.semantic_rank.map_or(String::new(), |r| format!(" ~{r}"));
                format!(
                    "{:>4} [{}/{} exact] [[{}]] ({}){} — {}\n       {}",
                    h.score, h.exact, h.matched, h.page.slug, h.kind, sem, h.summary, h.snippet
                )
            })
            .collect::<Vec<_>>()
            .join("\n")
    };
    for w in &warnings {
        listing.push_str(&format!("\n({w})"));
    }
    let hits_json = J::Arr(
        hits.iter()
            .map(|h| {
                let mut fields = vec![
                    ("slug", J::s(&h.page.slug)),
                    ("address", J::Str(page::address(&h.page.slug))),
                    ("kind", J::s(&h.kind)),
                    ("matched", J::Int(h.matched)),
                    ("exactMatched", J::Int(h.exact)),
                    ("score", J::Int(h.score)),
                    ("summary", J::s(&h.summary)),
                    ("snippet", J::s(&h.snippet)),
                    ("gated", J::opt(&h.gated)),
                ];
                if fused {
                    fields.push((
                        "semanticRank",
                        match h.semantic_rank {
                            Some(r) => J::Int(r),
                            None => J::Null,
                        },
                    ));
                }
                J::Obj(fields)
            })
            .collect(),
    );
    let code = if hits.is_empty() { 1 } else { 0 };
    let Some(read) = args.read else {
        let mut fields = vec![("terms", J::strs(&args.pos)), ("hits", hits_json)];
        if !warnings.is_empty() {
            fields.push(("warnings", J::strs(&warnings)));
        }
        return Ok(emit(args, J::Obj(fields), listing, code));
    };
    let read = read as usize;
    let sel: Vec<&Page> = hits
        .iter()
        .filter(|h| h.gated.is_empty())
        .take(read)
        .map(|h| h.page)
        .collect();
    let note: String = hits
        .iter()
        .take(read)
        .filter(|h| !h.gated.is_empty())
        .map(|h| {
            let s = &h.page.slug;
            format!("\n\n(gated [[{s}]] not read: `wiki read {s}` only when the task matches its trigger)")
        })
        .collect();
    let text = format!(
        "{listing}{}{note}",
        if sel.is_empty() {
            String::new()
        } else {
            format!("\n\n{}", page_text(&sel))
        }
    );
    let mut fields = vec![
        ("terms", J::strs(&args.pos)),
        ("hits", hits_json),
        ("pages", J::Arr(sel.iter().map(|p| p.json()).collect())),
    ];
    if !warnings.is_empty() {
        fields.push(("warnings", J::strs(&warnings)));
    }
    Ok(emit(args, J::Obj(fields), text, code))
}

fn cmd_backlinks(env: &Env, args: &Args) -> Result<Out, Out> {
    ensure_repo(env, args)?;
    let slug = link_target(&args.pos[0]);
    let mut pages = page::load_pages(&env.wiki, true);
    if args.ungated_only {
        pages.retain(|p| p.gated().is_empty());
    }
    if find(&pages, &slug).is_none() {
        return Err(usage(args, format!("no such page: {slug}")));
    }
    let mut back: Vec<&Page> = pages
        .iter()
        .filter(|p| p.slug != slug && p.links().contains(&slug))
        .collect();
    back.sort_by(|a, b| a.slug.cmp(&b.slug));
    let text = if back.is_empty() {
        "none".to_string()
    } else {
        back.iter()
            .map(|p| format!("[[{}]] — {}", p.slug, p.summary()))
            .collect::<Vec<_>>()
            .join("\n")
    };
    let names: Vec<&str> = back.iter().map(|p| p.slug.as_str()).collect();
    Ok(emit(
        args,
        J::Obj(vec![("slug", J::s(&slug)), ("backlinks", J::strs(&names))]),
        text,
        0,
    ))
}

fn cmd_index(env: &Env, args: &Args) -> Result<Out, Out> {
    ensure_repo(env, args)?;
    let pages = page::load_pages(&env.wiki, false);
    let Some(cwd) = args.cwd.as_deref().map(context::resolve_cwd) else {
        let text = context::render_index(&pages);
        let data = J::Obj(vec![(
            "pages",
            J::Arr(
                pages
                    .iter()
                    .map(|p| {
                        J::Obj(vec![
                            ("slug", J::s(&p.slug)),
                            ("address", J::Str(page::address(&p.slug))),
                            ("kind", J::Str(p.kind())),
                            ("summary", J::Str(p.summary())),
                            ("gated", J::opt(&p.gated())),
                        ])
                    })
                    .collect(),
            ),
        )]);
        return Ok(emit(args, data, py::rstrip(&text).to_string(), 0));
    };
    let sections = context::scoped_index(env, &pages, &cwd);
    let hubs: Vec<String> = context::hubs_for(env, &pages, &cwd)
        .into_iter()
        .map(|i| pages[i].slug.clone())
        .collect();
    let mut text = format!("# Wiki index for {cwd}\n");
    for (h, lines) in &sections {
        text.push_str(&format!("\n## {h}\n\n{}\n", lines.join("\n")));
    }
    let data = J::Obj(vec![
        ("cwd", J::s(&cwd)),
        ("hubs", J::strs(&hubs)),
        (
            "sections",
            J::Arr(
                sections
                    .iter()
                    .map(|(h, l)| J::Obj(vec![("heading", J::s(h)), ("lines", J::strs(l))]))
                    .collect(),
            ),
        ),
    ]);
    Ok(emit(args, data, py::rstrip(&text).to_string(), 0))
}

const DEJAVU_RECALL: &str = "- With dejavu installed, `wiki search` also ranks pages by meaning \
     (`--no-semantic` for literal words only; `--gated` never sends the query to it), and \
     `dejavu <terms>` searches past session transcripts for what was said.";

/// `agent_prompt()`: prompts/agent.md; with dejavu on PATH, the recall list names it.
fn agent_prompt(env: &Env) -> std::io::Result<String> {
    let text = py::read_text(&env.code.join("prompts/agent.md"), false)?;
    let text = py::rstrip(&text);
    let anchor = "Follow `[[slug]]` links.";
    Ok(if find_in_path("dejavu").is_some() {
        text.replacen(anchor, &format!("{anchor}\n{DEJAVU_RECALL}"), 1)
    } else {
        text.to_string()
    })
}

fn cmd_context(env: &Env, args: &Args) -> Result<Out, Out> {
    ensure_repo(env, args)?;
    let budget = args.budget.unwrap_or(16000);
    if budget < 1 {
        return Err(usage(args, "--budget-chars must be at least 1".into()));
    }
    let raw = match args.cwd.as_deref() {
        Some(c) if !c.is_empty() => c.to_string(),
        _ => cwd_now(),
    };
    let mut data = context::context_with_notes(env, &context::resolve_cwd(&raw), budget);
    if args.instructions {
        let head = agent_prompt(env).map_err(|e| Out {
            text: format!("wiki: prompts/agent.md: {e}"),
            code: 1,
        })?;
        data.text = py::rstrip(&format!("{}\n\n{}", py::rstrip(&head), data.text)).to_string();
    }
    let text = py::rstrip(&data.text).to_string();
    Ok(emit(args, data.json(), text, 0))
}

/// `cmd_hook`: never fails; prints nothing on any problem and exits 0.
fn cmd_hook(env: &Env, args: &Args) -> Out {
    let format = args.pos[0].as_str();
    let text = (|| -> Option<String> {
        let mut raw = String::new();
        let stdin = std::io::stdin();
        if !stdin.is_terminal() {
            stdin.lock().read_to_string(&mut raw).ok()?;
        }
        let data = if py::strip(&raw).is_empty() {
            json::V::Obj(Vec::new())
        } else {
            json::loads(&raw)?
        };
        let cwd = match data.get("cwd").and_then(json::V::as_str) {
            Some(c) if std::path::Path::new(c).is_dir() => c.to_string(),
            _ => cwd_now(),
        };
        if !env.wiki.join(".git").exists() {
            return None;
        }
        let head = format!("{}\n\n", py::rstrip(&agent_prompt(env).ok()?));
        let cap = if format == "claude" { 10000 } else { 16000 };
        let budget = 16000.min(cap - py::chars(&head) as i64 - 100);
        let ctx = context::context_with_notes(env, &context::resolve_cwd(&cwd), budget);
        Some(py::rstrip(&format!("{head}{}", ctx.text)).to_string())
    })()
    .unwrap_or_default();
    if text.is_empty() {
        return Out {
            text: String::new(),
            code: 0,
        };
    }
    if format == "text" {
        return Out {
            text: format!("{text}\n"),
            code: 0,
        };
    }
    let mut reply = vec![(
        "hookSpecificOutput",
        J::Obj(vec![
            ("hookEventName", J::s("SessionStart")),
            ("additionalContext", J::Str(text)),
        ]),
    )];
    if format == "droid" {
        reply.push(("suppressOutput", J::Bool(true)));
    }
    Out {
        text: format!("{}\n", py::dumps_ascii(&J::Obj(reply))),
        code: 0,
    }
}

fn main() {
    let mut argv: Vec<String> = std::env::args().skip(1).collect();
    let env = Env::new();
    let invoked = std::env::args().next().unwrap_or_default();
    if std::path::Path::new(&invoked)
        .file_name()
        .is_some_and(|n| n == "pending")
    {
        argv.insert(0, "pending".into());
    }
    if argv.first().is_some_and(|v| v == "serve-api") {
        std::process::exit(api::main(&env, &argv[1..]));
    }
    if argv.first().is_some_and(|v| v == "mcp") {
        std::process::exit(mcp::main(&argv[1..]));
    }
    if let Some(cfg) = remote::config(&env) {
        if argv
            .first()
            .is_some_and(|v| api::VERBS.contains(&v.as_str()))
        {
            remote::run(cfg, &argv);
        }
        if !env.code.join("wiki.py").is_file() {
            eprintln!(
                "wiki: this machine uses the hosted wiki{}, which serves {}; run other verbs where the wiki store lives",
                cfg.as_ref()
                    .map_or(String::new(), |r| format!(" at {}", r.url)),
                api::VERBS.join(", ")
            );
            std::process::exit(2);
        }
    }
    let Some(verb) = argv.first().cloned() else {
        fallback(&env, &argv)
    };
    if !matches!(
        verb.as_str(),
        "search" | "read" | "context" | "hook" | "index" | "backlinks"
    ) {
        fallback(&env, &argv);
    }
    let Some(args) = parse(&verb, &argv[1..]) else {
        fallback(&env, &argv)
    };
    let out = match verb.as_str() {
        "hook" => cmd_hook(&env, &args),
        v => {
            let r = match v {
                "search" => cmd_search(&env, &args),
                "read" => cmd_read(&env, &args),
                "context" => cmd_context(&env, &args),
                "index" => cmd_index(&env, &args),
                _ => cmd_backlinks(&env, &args),
            };
            let mut o = r.unwrap_or_else(|e| e);
            o.text.push('\n');
            o
        }
    };
    let mut stdout = std::io::stdout().lock();
    // A closed pipe (`| head`) is not an error.
    let _ = stdout
        .write_all(out.text.as_bytes())
        .and_then(|_| stdout.flush());
    std::process::exit(out.code);
}

#[cfg(test)]
mod tests {
    use super::*;

    fn v(s: &[&str]) -> Vec<String> {
        s.iter().map(|x| x.to_string()).collect()
    }

    #[test]
    fn parses_like_argparse_or_defers() {
        let a = parse(
            "search",
            &v(&["a", "--read", "2", "b", "--cwd=.", "-n", "-3"]),
        )
        .unwrap();
        assert_eq!(
            (a.pos, a.read, a.cwd.as_deref(), a.n),
            (v(&["a", "b"]), Some(2), Some("."), Some(-3))
        );
        assert_eq!(
            parse("search", &v(&["a", "--read", "x"])).unwrap().read,
            Some(1)
        );
        assert!(parse("search", &v(&["a", "--read=0"])).is_none());
        assert!(parse("search", &v(&["a", "--js"])).is_none());
        assert!(parse("search", &v(&["a", "--json", "b"])).is_none());
        assert!(parse("read", &v(&[])).is_none());
        assert!(parse("hook", &v(&["agy"])).is_none());
        assert!(parse("context", &v(&["--budget-chars", "1_0"])).is_none());
        assert_eq!(
            parse("context", &v(&["--budget-chars", "-4"]))
                .unwrap()
                .budget,
            Some(-4)
        );
    }
}
