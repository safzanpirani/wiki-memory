//! `wiki mcp`: a read-only MCP server on stdio (newline-delimited JSON-RPC 2.0) for agents that have no
//! session hook, such as Cursor, Claude Desktop or Codex without our hook. Each tool call runs this same
//! binary with one verb, so it prints what the CLI prints: from the hosted wiki when a remote is
//! configured, else from the local store. Tools: `wiki_search`, `wiki_read`, `wiki_backlinks`,
//! `wiki_context`. Nothing here writes: saving a fact stays `wiki note`.

use crate::json::{self, V};
use crate::py::{self, J};
use std::io::{BufRead, Write};
use std::process::{Command, Stdio};

const VERSIONS: [&str; 4] = ["2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05"];
const SEARCH_LIMIT: i128 = 8;

fn prop(kind: &'static str, description: &str) -> J {
    J::Obj(vec![
        ("type", J::s(kind)),
        ("description", J::s(description)),
    ])
}

fn tool(name: &str, description: &str, props: Vec<(String, J)>, required: &[&str]) -> J {
    J::Obj(vec![
        ("name", J::s(name)),
        ("description", J::s(description)),
        (
            "inputSchema",
            J::Obj(vec![
                ("type", J::s("object")),
                ("properties", J::Map(props)),
                ("required", J::strs(required)),
            ]),
        ),
        (
            "annotations",
            J::Obj(vec![
                ("readOnlyHint", J::Bool(true)),
                ("openWorldHint", J::Bool(name == "wiki_search")),
            ]),
        ),
    ])
}

fn tools() -> J {
    let cwd = || {
        (
            "cwd".to_string(),
            prop(
                "string",
                "Absolute project directory; limits hits to global pages and that project's pages",
            ),
        )
    };
    J::Arr(vec![
        tool(
            "wiki_search",
            "Search the wiki (shared agent memory of hosts, tools, projects and rules) and return \
             ranked pages with a matching line each. Search before saying a fact is unknown.",
            vec![
                (
                    "query".into(),
                    prop(
                        "string",
                        "Words or a plain question, e.g. 'which port does the API server use'",
                    ),
                ),
                cwd(),
                (
                    "limit".into(),
                    prop("integer", "Most hits to return (default 8)"),
                ),
                (
                    "read".into(),
                    prop(
                        "integer",
                        "Also return the full text of the top N pages (default 0)",
                    ),
                ),
                (
                    "semantic".into(),
                    prop(
                        "boolean",
                        "Fuse in meaning-based search (default follows CLI); set false for sensitive queries",
                    ),
                ),
            ],
            &["query"],
        ),
        tool(
            "wiki_read",
            "Print non-gated wiki pages in full by slug (the name in [[double brackets]]).",
            vec![(
                "slugs".into(),
                J::Obj(vec![
                    ("type", J::s("array")),
                    ("items", J::Obj(vec![("type", J::s("string"))])),
                    ("description", J::s("Page slugs, e.g. [\"host-main\"]")),
                ]),
            )],
            &["slugs"],
        ),
        tool(
            "wiki_backlinks",
            "List the non-gated wiki pages that link to a non-gated page.",
            vec![("slug".into(), prop("string", "Page slug"))],
            &["slug"],
        ),
        tool(
            "wiki_context",
            "The block a session starts with for a project: the scoped page index plus the project hub \
             and core pages (rules, who the user is). Call once at the start of work in a project.",
            vec![cwd()],
            &["cwd"],
        ),
    ])
}

fn int(v: Option<&V>) -> Option<i128> {
    match v {
        Some(V::Int(i)) => Some(*i),
        _ => None,
    }
}

fn string<'a>(v: Option<&'a V>) -> Option<&'a str> {
    v.and_then(V::as_str)
        .map(py::strip)
        .filter(|s| !s.is_empty())
}

/// The CLI argv for one tool call, or the reason the arguments do not fit.
fn argv(name: &str, args: Option<&V>) -> Result<Vec<String>, String> {
    let get = |k: &str| args.and_then(|a| a.get(k));
    let mut out: Vec<String> = Vec::new();
    // a positional that looks like a flag goes after `--`
    let positionals = |out: &mut Vec<String>, items: Vec<String>| {
        if items.iter().any(|t| t.starts_with('-')) {
            out.push("--".into());
        }
        out.extend(items);
    };
    match name {
        "wiki_search" => {
            let query = string(get("query")).ok_or("query is required")?;
            let limit = int(get("limit")).unwrap_or(SEARCH_LIMIT).clamp(1, 50);
            out.extend(["search".into(), "-n".into(), limit.to_string()]);
            if let Some(cwd) = string(get("cwd")) {
                out.push(format!("--cwd={cwd}"));
            }
            match get("semantic") {
                Some(V::Bool(true)) => out.push("--semantic".into()),
                Some(V::Bool(false)) => out.push("--no-semantic".into()),
                Some(_) => return Err("semantic must be a boolean".into()),
                None => {}
            }
            if let Some(n) = int(get("read")).filter(|n| *n > 0) {
                out.push(format!("--read={}", n.min(5)));
            }
            positionals(
                &mut out,
                query.split_whitespace().map(String::from).collect(),
            );
        }
        "wiki_read" => {
            let slugs: Vec<String> = match get("slugs") {
                Some(V::Arr(items)) => items
                    .iter()
                    .filter_map(|v| string(Some(v)))
                    .map(String::from)
                    .collect(),
                Some(V::Str(s)) => s.split_whitespace().map(String::from).collect(),
                _ => Vec::new(),
            };
            if slugs.is_empty() {
                return Err("slugs is required".into());
            }
            out.extend(["read".into(), "--ungated-only".into()]);
            positionals(&mut out, slugs);
        }
        "wiki_backlinks" => {
            let slug = string(get("slug")).ok_or("slug is required")?;
            out.extend(["backlinks".into(), "--ungated-only".into()]);
            positionals(&mut out, vec![slug.into()]);
        }
        "wiki_context" => {
            let cwd = string(get("cwd")).ok_or("cwd is required")?;
            out.extend(["context".into(), format!("--cwd={cwd}")]);
        }
        _ => return Err(format!("unknown tool: {name}")),
    }
    Ok(out)
}

/// (text, is_error) of running this binary with `argv`. `search` exits 1 for no hits, which is an answer.
fn run(argv: &[String]) -> (String, bool) {
    let exe = match std::env::current_exe() {
        Ok(e) => e,
        Err(e) => return (format!("wiki: {e}"), true),
    };
    match Command::new(exe).args(argv).stdin(Stdio::null()).output() {
        Ok(o) => {
            let code = o.status.code().unwrap_or(1);
            let mut text = String::from_utf8_lossy(&o.stdout).into_owned();
            let ok = code == 0
                || (code == 1
                    && argv[0] == "search"
                    && o.stderr.is_empty()
                    && py::rstrip(&text).split('\n').next() == Some("no hits"));
            if !ok {
                text.push_str(&String::from_utf8_lossy(&o.stderr));
            }
            (py::rstrip(&text).to_string(), !ok)
        }
        Err(e) => (format!("wiki: {e}"), true),
    }
}

fn id_of(v: &V) -> J {
    match v {
        V::Int(i) => J::Int(*i as i64),
        V::Str(s) => J::s(s),
        _ => J::Null,
    }
}

fn reply(id: J, result: J) -> String {
    py::dumps_ascii(&J::Obj(vec![
        ("jsonrpc", J::s("2.0")),
        ("id", id),
        ("result", result),
    ]))
}

fn error(id: J, code: i64, message: &str) -> String {
    py::dumps_ascii(&J::Obj(vec![
        ("jsonrpc", J::s("2.0")),
        ("id", id),
        (
            "error",
            J::Obj(vec![("code", J::Int(code)), ("message", J::s(message))]),
        ),
    ]))
}

/// The response line to one request line; None for a notification.
pub fn handle(line: &str) -> Option<String> {
    let Some(msg) = json::loads(line) else {
        return Some(error(J::Null, -32700, "parse error"));
    };
    let method = msg.get("method").and_then(V::as_str).unwrap_or("");
    let id = msg.get("id")?; // a notification (`notifications/initialized` …) gets no answer
    let id = id_of(id);
    let params = msg.get("params");
    Some(match method {
        "initialize" => {
            let asked = params
                .and_then(|p| p.get("protocolVersion"))
                .and_then(V::as_str)
                .unwrap_or("");
            let version = VERSIONS
                .iter()
                .find(|v| **v == asked)
                .unwrap_or(&VERSIONS[0]);
            reply(
                id,
                J::Obj(vec![
                    ("protocolVersion", J::s(version)),
                    (
                        "capabilities",
                        J::Obj(vec![(
                            "tools",
                            J::Obj(vec![("listChanged", J::Bool(false))]),
                        )]),
                    ),
                    (
                        "serverInfo",
                        J::Obj(vec![
                            ("name", J::s("wiki-memory")),
                            ("version", J::s(env!("CARGO_PKG_VERSION"))),
                        ]),
                    ),
                    (
                        "instructions",
                        J::s(
                            "The wiki: shared agent memory of hosts, tools, projects and rules. \
                             Call wiki_context for the project once, wiki_search before saying a fact is \
                             unknown, then wiki_read the pages it names.",
                        ),
                    ),
                ]),
            )
        }
        "ping" => reply(id, J::Obj(Vec::new())),
        "tools/list" => reply(id, J::Obj(vec![("tools", tools())])),
        "tools/call" => {
            let name = params
                .and_then(|p| p.get("name"))
                .and_then(V::as_str)
                .unwrap_or("");
            match argv(name, params.and_then(|p| p.get("arguments"))) {
                Err(e) if e.starts_with("unknown tool") => error(id, -32602, &e),
                Err(e) => tool_result(id, &e, true),
                Ok(a) => {
                    let (text, is_error) = run(&a);
                    tool_result(id, &text, is_error)
                }
            }
        }
        _ => error(id, -32601, &format!("method not found: {method}")),
    })
}

fn tool_result(id: J, text: &str, is_error: bool) -> String {
    reply(
        id,
        J::Obj(vec![
            (
                "content",
                J::Arr(vec![J::Obj(vec![
                    ("type", J::s("text")),
                    ("text", J::s(text)),
                ])]),
            ),
            ("isError", J::Bool(is_error)),
        ]),
    )
}

pub fn main(args: &[String]) -> i32 {
    if args.len() == 1 && matches!(args[0].as_str(), "-h" | "--help") {
        println!(
            "usage: wiki mcp\n\nRead-only MCP server on stdio (tools: wiki_search, wiki_read, wiki_backlinks, wiki_context)."
        );
        return 0;
    }
    if !args.is_empty() {
        eprintln!("wiki mcp: takes no arguments (usage: wiki mcp)");
        return 2;
    }
    let stdin = std::io::stdin().lock();
    let mut stdout = std::io::stdout().lock();
    for line in stdin.lines() {
        let Ok(line) = line else { return 1 };
        if py::strip(&line).is_empty() {
            continue;
        }
        if let Some(out) = handle(&line)
            && writeln!(stdout, "{out}")
                .and_then(|_| stdout.flush())
                .is_err()
        {
            return 0;
        }
    }
    0
}

#[cfg(test)]
mod tests {
    use super::*;

    fn args(s: &str) -> Vec<String> {
        let v = json::loads(s);
        argv("wiki_search", v.as_ref()).unwrap()
    }

    #[test]
    fn search_argv_keeps_flag_like_terms_positional() {
        assert_eq!(
            args(r#"{"query": "gpu dash port", "semantic": false, "limit": 3}"#),
            ["search", "-n", "3", "--no-semantic", "gpu", "dash", "port"]
        );
        assert_eq!(
            args(r#"{"query": "--read flag", "cwd": "/x", "read": 9}"#),
            [
                "search", "-n", "8", "--cwd=/x", "--read=5", "--", "--read", "flag"
            ]
        );
    }

    #[test]
    fn protocol() {
        let init = handle(r#"{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-03-26"}}"#).unwrap();
        assert!(
            init.contains(r#""protocolVersion": "2025-03-26""#),
            "{init}"
        );
        assert!(handle(r#"{"jsonrpc":"2.0","method":"notifications/initialized"}"#).is_none());
        let list = handle(r#"{"jsonrpc":"2.0","id":"a","method":"tools/list"}"#).unwrap();
        for t in ["wiki_search", "wiki_read", "wiki_backlinks", "wiki_context"] {
            assert!(list.contains(t));
        }
        let missing = handle(r#"{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"wiki_read","arguments":{}}}"#).unwrap();
        assert!(missing.contains(r#""isError": true"#), "{missing}");
        let unknown = handle(r#"{"jsonrpc":"2.0","id":3,"method":"nope"}"#).unwrap();
        assert!(unknown.contains("-32601"));
    }
}
