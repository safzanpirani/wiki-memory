//! The hosted wiki end to end: `wiki serve-api` on loopback over a temp store, and this binary as its
//! client in remote mode. Needs python3 for the verbs wiki.py serves (`note`, `notes`).

use std::io::{BufRead, BufReader, Read, Write};
use std::net::TcpStream;
use std::os::unix::fs::PermissionsExt;
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};

const BIN: &str = env!("CARGO_BIN_EXE_wiki");
const TOKEN: &str = "test-token-0123456789-abcdefghijklmnop";

struct Fixture {
    root: PathBuf,
    server: Child,
    addr: String,
}

impl Drop for Fixture {
    fn drop(&mut self) {
        let _ = self.server.kill();
        let _ = self.server.wait();
        let _ = std::fs::remove_dir_all(&self.root);
    }
}

fn page(dir: &Path, slug: &str, extra: &str, body: &str) {
    std::fs::write(
        dir.join(format!("{slug}.md")),
        format!(
            "---\ntitle: {slug}\nsummary: about {slug}\nkind: topic\nscope: global\nupdated: 2026-12-07\n{extra}---\n{body}\n"
        ),
    )
    .unwrap();
}

fn start() -> Fixture {
    let root = std::env::temp_dir().join(format!("wiki-remote-{}", std::process::id()));
    let _ = std::fs::remove_dir_all(&root);
    for d in [
        "store/pages",
        "store/inbox",
        "state",
        "server-home",
        "client-home",
        "work",
    ] {
        std::fs::create_dir_all(root.join(d)).unwrap();
    }
    let pages = root.join("store/pages");
    page(&pages, "open-zebra", "", "The zebra open fact.");
    page(
        &pages,
        "gated-zebra",
        "gated: the task is about the zebra vault\n",
        "ZEBRA GATED BODY [[open-zebra]]",
    );
    let fake = root.join("fake-dejavu");
    std::fs::write(
        &fake,
        "#!/bin/sh\n[ \"${HOME##*/}\" = server-home ] || exit 7\nprintf '%s\\n' '[{\"source\":\"wiki\",\"name\":\"open-zebra.md\"}]'\n",
    )
    .unwrap();
    std::fs::set_permissions(&fake, std::fs::Permissions::from_mode(0o700)).unwrap();
    let token = root.join("token");
    std::fs::write(&token, format!("{TOKEN}\n")).unwrap();
    std::fs::set_permissions(&token, std::fs::Permissions::from_mode(0o600)).unwrap();
    let wiki_py = Path::new(env!("CARGO_MANIFEST_DIR")).join("../wiki.py");
    std::fs::write(
        root.join("server-home/.gitconfig"),
        "[user]\nname = Wiki Writer\nemail = writer@example.invalid\n",
    )
    .unwrap();
    assert!(
        Command::new("python3")
            .arg(&wiki_py)
            .arg("init")
            .env_clear()
            .env("PATH", std::env::var_os("PATH").unwrap())
            .env("HOME", root.join("server-home"))
            .env("WIKI_HOME", root.join("store"))
            .status()
            .unwrap()
            .success()
    );
    let mut server = Command::new(BIN)
        .args(["serve-api", "--listen", "127.0.0.1:0", "--token-file"])
        .arg(&token)
        .env_clear()
        .env("PATH", std::env::var_os("PATH").unwrap())
        .env("HOME", root.join("server-home"))
        .env("WIKI_HOME", root.join("store"))
        .env("WIKI_STATE", root.join("state"))
        .env("WIKI_PY", &wiki_py)
        .env("WIKI_DEJAVU", &fake)
        .env("WIKI_SEMANTIC", "1")
        .stderr(Stdio::piped())
        .spawn()
        .unwrap();
    let mut line = String::new();
    BufReader::new(server.stderr.take().unwrap())
        .read_line(&mut line)
        .unwrap();
    let addr = line
        .split("listening on ")
        .nth(1)
        .and_then(|r| r.split(',').next())
        .unwrap_or_else(|| panic!("no listen line: {line:?}"))
        .to_string();
    Fixture { root, server, addr }
}

fn raw(addr: &str, req: &str) -> String {
    let mut s = TcpStream::connect(addr).unwrap();
    s.write_all(req.as_bytes()).unwrap();
    let mut out = String::new();
    s.read_to_string(&mut out).unwrap();
    out
}

fn client(f: &Fixture, args: &[&str], stdin: &str) -> (i32, String, String) {
    client_env(f, args, stdin, &[])
}

fn client_env(
    f: &Fixture,
    args: &[&str],
    stdin: &str,
    env: &[(&str, &str)],
) -> (i32, String, String) {
    let mut c = Command::new(BIN)
        .args(args)
        .env_clear()
        .env("PATH", std::env::var("PATH").unwrap_or_default())
        .env("HOME", f.root.join("client-home"))
        .env("WIKI_REMOTE_URL", format!("http://{}", f.addr))
        .env("WIKI_REMOTE_TOKEN_FILE", f.root.join("token"))
        .env("WIKI_HOST", "testclient.tail")
        .envs(env.iter().copied())
        .current_dir(f.root.join("work"))
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .unwrap();
    c.stdin.take().unwrap().write_all(stdin.as_bytes()).unwrap();
    let o = c.wait_with_output().unwrap();
    (
        o.status.code().unwrap_or(-1),
        String::from_utf8_lossy(&o.stdout).into_owned(),
        String::from_utf8_lossy(&o.stderr).into_owned(),
    )
}

#[test]
fn hosted_wiki_end_to_end() {
    let f = start();
    let work = std::fs::canonicalize(f.root.join("work")).unwrap();
    let work = work.to_str().unwrap();

    assert!(raw(&f.addr, "GET /health HTTP/1.1\r\n\r\n").starts_with("HTTP/1.1 200"));
    let body = r#"{"argv": ["search", "zebra"], "cwd": "/", "home": "/", "host": "h"}"#;
    let post = |auth: &str| {
        raw(
            &f.addr,
            &format!(
                "POST /v1/run HTTP/1.1\r\n{auth}Content-Length: {}\r\n\r\n{body}",
                body.len()
            ),
        )
    };
    assert!(post("").starts_with("HTTP/1.1 401"));
    assert!(
        post("Authorization: Bearer wrong-token-0123456789-abcdefghijklmn\r\n")
            .starts_with("HTTP/1.1 401")
    );
    let ok = post(&format!("Authorization: Bearer {TOKEN}\r\n"));
    assert!(ok.starts_with("HTTP/1.1 200"), "{ok}");
    let bad_verb = r#"{"argv": ["dream"], "cwd": "/", "home": "/", "host": "h"}"#;
    let refused = raw(
        &f.addr,
        &format!(
            "POST /v1/run HTTP/1.1\r\nAuthorization: Bearer {TOKEN}\r\nContent-Length: {}\r\n\r\n{bad_verb}",
            bad_verb.len()
        ),
    );
    assert!(refused.starts_with("HTTP/1.1 400"), "{refused}");

    // search: the open page with its text, the gated one by trigger only
    let (code, out, err) = client(&f, &["search", "zebra"], "");
    assert_eq!(code, 0, "{err}");
    assert!(out.contains("[[open-zebra]]"), "{out}");
    assert!(out.contains(" ~1"), "{out}");
    assert!(!out.contains("ZEBRA GATED BODY"), "{out}");
    let disabled = [("WIKI_SEMANTIC", "0")];
    let (code, out, err) = client_env(&f, &["search", "zebra"], "", &disabled);
    assert_eq!(code, 0, "{out}{err}");
    assert!(!out.contains(" ~1"), "{out}");
    let (code, out, err) = client_env(&f, &["search", "stripe", "--semantic"], "", &disabled);
    assert_eq!(code, 0, "{out}{err}");
    assert!(out.contains("[[open-zebra]] (topic) ~1"), "{out}");

    // context: for this machine's directory, without gated bodies
    let (code, out, err) = client(&f, &["context"], "");
    assert_eq!(code, 0, "{err}");
    assert!(
        out.starts_with(&format!("# Wiki memory for {work}\n")),
        "{out}"
    );
    assert!(!out.contains("ZEBRA GATED BODY"), "{out}");

    // hook: the input's cwd is read on the client
    let (code, out, _) = client(&f, &["hook", "claude"], &format!("{{\"cwd\": \"{work}\"}}"));
    assert_eq!(code, 0);
    assert!(
        out.contains("\"additionalContext\"") && out.contains("Wiki memory for"),
        "{out}"
    );
    assert!(!out.contains("ZEBRA GATED BODY"), "{out}");

    // read: an explicit read of a gated page returns its body
    let (code, out, _) = client(&f, &["read", "gated-zebra"], "");
    assert_eq!(code, 0);
    assert!(out.contains("ZEBRA GATED BODY"), "{out}");
    let (code, out, err) = client(
        &f,
        &["mcp"],
        concat!(
            "{\"jsonrpc\":\"2.0\",\"id\":1,\"method\":\"tools/call\",\"params\":",
            "{\"name\":\"wiki_read\",\"arguments\":{\"slugs\":[\"gated-zebra\"]}}}\n",
            "{\"jsonrpc\":\"2.0\",\"id\":2,\"method\":\"tools/call\",\"params\":",
            "{\"name\":\"wiki_backlinks\",\"arguments\":{\"slug\":\"open-zebra\"}}}\n"
        ),
    );
    assert_eq!(code, 0, "{err}");
    let (read, backlinks) = out.split_once('\n').unwrap();
    assert!(
        read.contains("\"isError\": true") && !read.contains("ZEBRA GATED BODY"),
        "{read}"
    );
    assert!(
        backlinks.contains("\"isError\": false") && !backlinks.contains("gated-zebra"),
        "{backlinks}"
    );

    // note: lands in the store with this machine's host and directory, visible at once
    let (code, out, err) = client(
        &f,
        &["note", "--type", "project", "--title", "Remote note"],
        "remote body\n",
    );
    assert_eq!(code, 0, "{out}{err}");
    let notes: Vec<_> = std::fs::read_dir(f.root.join("store/inbox"))
        .unwrap()
        .flatten()
        .filter(|e| e.path().extension().is_some_and(|x| x == "md"))
        .collect();
    assert_eq!(notes.len(), 1);
    let text = std::fs::read_to_string(notes[0].path()).unwrap();
    assert!(text.contains("host: testclient\n"), "{text}");
    assert!(text.contains(&format!("cwd: {work}\n")), "{text}");
    let (_, out, _) = client(&f, &["notes", "--cwd", "."], "");
    assert!(out.contains("Remote note"), "{out}");

    let (code, out, err) = client(
        &f,
        &[
            "note",
            "--type",
            "project",
            "--title",
            "Update",
            "--page",
            "open-zebra",
        ],
        "new page fact\n",
    );
    assert_eq!(code, 0, "{out}{err}");
    assert!(out.contains("added to [[open-zebra]]"), "{out}");

    // a gated note: listed by title, never its body
    let (code, _, err) = client(
        &f,
        &[
            "note",
            "--type",
            "project",
            "--title",
            "Vault",
            "--gated",
            "zebra vault",
            "--body",
            "VAULT SECRET",
        ],
        "",
    );
    assert_eq!(code, 0, "{err}");
    let (_, out, _) = client(&f, &["notes", "--all", "--json"], "");
    assert!(
        out.contains("Vault") && !out.contains("VAULT SECRET"),
        "{out}"
    );
    let (_, out, _) = client(&f, &["context"], "");
    assert!(!out.contains("VAULT SECRET"), "{out}");

    // usage errors keep their exit code and stderr
    let (code, _, err) = client(
        &f,
        &["note", "--type", "nope", "--title", "x", "--body", "y"],
        "",
    );
    assert_eq!(code, 2, "{err}");
}
