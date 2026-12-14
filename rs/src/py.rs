//! Python semantics the port must reproduce byte for byte: `str.isspace`/`split`/`strip`/
//! `splitlines`, code-point slicing, `repr` of a list, `json.dumps` (pretty and ASCII), text-mode
//! file reads, and `os.path.expanduser`/`realpath`.

use std::fmt::Write as _;
use std::path::Path;

/// `str.isspace()`: Unicode White_Space plus the four information separators Python counts.
pub fn is_space(c: char) -> bool {
    c.is_whitespace() || ('\x1c'..='\x1f').contains(&c)
}

pub fn strip(s: &str) -> &str {
    s.trim_matches(is_space)
}

pub fn lstrip(s: &str) -> &str {
    s.trim_start_matches(is_space)
}

pub fn rstrip(s: &str) -> &str {
    s.trim_end_matches(is_space)
}

/// `" ".join(s.split())`
pub fn squash(s: &str) -> String {
    let mut out = String::with_capacity(s.len());
    for w in s.split(is_space).filter(|w| !w.is_empty()) {
        if !out.is_empty() {
            out.push(' ');
        }
        out.push_str(w);
    }
    out
}

/// `str.splitlines()` without keepends.
pub fn splitlines(s: &str) -> Vec<&str> {
    let mut lines = Vec::new();
    let mut start = 0;
    let mut it = s.char_indices().peekable();
    while let Some((i, c)) = it.next() {
        let brk = matches!(
            c,
            '\n' | '\r'
                | '\x0b'
                | '\x0c'
                | '\x1c'
                | '\x1d'
                | '\x1e'
                | '\u{85}'
                | '\u{2028}'
                | '\u{2029}'
        );
        if !brk {
            continue;
        }
        lines.push(&s[start..i]);
        let mut end = i + c.len_utf8();
        if c == '\r'
            && let Some(&(j, '\n')) = it.peek()
        {
            end = j + 1;
            it.next();
        }
        start = end;
    }
    if start < s.len() {
        lines.push(&s[start..]);
    }
    lines
}

pub fn chars(s: &str) -> usize {
    s.chars().count()
}

/// `s[:n]` for n >= 0, in code points.
pub fn take(s: &str, n: usize) -> &str {
    match s.char_indices().nth(n) {
        Some((i, _)) => &s[..i],
        None => s,
    }
}

/// `str(list_of_str)`, i.e. the list's `repr`.
pub fn repr_list(items: &[String]) -> String {
    let mut out = String::from("[");
    for (i, s) in items.iter().enumerate() {
        if i > 0 {
            out.push_str(", ");
        }
        repr_str(&mut out, s);
    }
    out.push(']');
    out
}

fn repr_str(out: &mut String, s: &str) {
    let q = if s.contains('\'') && !s.contains('"') {
        '"'
    } else {
        '\''
    };
    out.push(q);
    for c in s.chars() {
        match c {
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            c if c == q => {
                out.push('\\');
                out.push(c);
            }
            c if !printable(c) => {
                let n = c as u32;
                if n <= 0xff {
                    let _ = write!(out, "\\x{n:02x}");
                } else if n <= 0xffff {
                    let _ = write!(out, "\\u{n:04x}");
                } else {
                    let _ = write!(out, "\\U{n:08x}");
                }
            }
            c => out.push(c),
        }
    }
    out.push(q);
}

/// Approximates `str.isprintable()` for the characters a page could plausibly hold.
fn printable(c: char) -> bool {
    let n = c as u32;
    !(n < 0x20
        || (0x7f..=0xa0).contains(&n)
        || n == 0xad
        || (0x2000..=0x200f).contains(&n)
        || (0x2028..=0x202f).contains(&n)
        || (0x205f..=0x206f).contains(&n)
        || n == 0x3000
        || n == 0xfeff
        || (0xd800..=0xdfff).contains(&n)
        || (0xe000..=0xf8ff).contains(&n)
        || (0xfff9..=0xfffb).contains(&n))
}

// ---- JSON -------------------------------------------------------------------------------------

/// A value shaped like the dicts and lists wiki.py hands to `json.dumps`; objects keep insertion order.
pub enum J {
    Null,
    Bool(bool),
    Int(i64),
    Str(String),
    Arr(Vec<J>),
    Obj(Vec<(&'static str, J)>),
    /// An object with owned keys (page frontmatter).
    Map(Vec<(String, J)>),
}

impl J {
    pub fn s(v: &str) -> J {
        J::Str(v.to_string())
    }
    pub fn opt(v: &str) -> J {
        if v.is_empty() { J::Null } else { J::s(v) }
    }
    pub fn strs<S: AsRef<str>>(v: &[S]) -> J {
        J::Arr(v.iter().map(|s| J::s(s.as_ref())).collect())
    }
}

/// `json.dumps(v, indent=2, ensure_ascii=False)`
pub fn dumps_pretty(v: &J) -> String {
    let mut out = String::new();
    pretty(&mut out, v, 0);
    out
}

fn pretty(out: &mut String, v: &J, depth: usize) {
    let pad = |out: &mut String, d: usize| {
        out.push('\n');
        for _ in 0..d {
            out.push_str("  ");
        }
    };
    match v {
        J::Arr(items) if !items.is_empty() => {
            out.push('[');
            for (i, x) in items.iter().enumerate() {
                if i > 0 {
                    out.push(',');
                }
                pad(out, depth + 1);
                pretty(out, x, depth + 1);
            }
            pad(out, depth);
            out.push(']');
        }
        J::Obj(items) if !items.is_empty() => {
            out.push('{');
            for (i, (k, x)) in items.iter().enumerate() {
                if i > 0 {
                    out.push(',');
                }
                pad(out, depth + 1);
                string(out, k, false);
                out.push_str(": ");
                pretty(out, x, depth + 1);
            }
            pad(out, depth);
            out.push('}');
        }
        J::Map(items) if !items.is_empty() => {
            out.push('{');
            for (i, (k, x)) in items.iter().enumerate() {
                if i > 0 {
                    out.push(',');
                }
                pad(out, depth + 1);
                string(out, k, false);
                out.push_str(": ");
                pretty(out, x, depth + 1);
            }
            pad(out, depth);
            out.push('}');
        }
        other => compact(out, other, false),
    }
}

/// `json.dumps(v)`: one line, `, ` and `: ` separators, ASCII only.
pub fn dumps_ascii(v: &J) -> String {
    let mut out = String::new();
    compact(&mut out, v, true);
    out
}

fn compact(out: &mut String, v: &J, ascii: bool) {
    match v {
        J::Null => out.push_str("null"),
        J::Bool(b) => out.push_str(if *b { "true" } else { "false" }),
        J::Int(n) => {
            let _ = write!(out, "{n}");
        }
        J::Str(s) => string(out, s, ascii),
        J::Arr(items) => {
            out.push('[');
            for (i, x) in items.iter().enumerate() {
                if i > 0 {
                    out.push_str(", ");
                }
                compact(out, x, ascii);
            }
            out.push(']');
        }
        J::Obj(items) => {
            out.push('{');
            for (i, (k, x)) in items.iter().enumerate() {
                if i > 0 {
                    out.push_str(", ");
                }
                string(out, k, ascii);
                out.push_str(": ");
                compact(out, x, ascii);
            }
            out.push('}');
        }
        J::Map(items) => {
            out.push('{');
            for (i, (k, x)) in items.iter().enumerate() {
                if i > 0 {
                    out.push_str(", ");
                }
                string(out, k, ascii);
                out.push_str(": ");
                compact(out, x, ascii);
            }
            out.push('}');
        }
    }
}

fn string(out: &mut String, s: &str, ascii: bool) {
    out.push('"');
    for c in s.chars() {
        match c {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            '\x08' => out.push_str("\\b"),
            '\x0c' => out.push_str("\\f"),
            c if (c as u32) < 0x20 => {
                let _ = write!(out, "\\u{:04x}", c as u32);
            }
            c if ascii && !(' '..='~').contains(&c) => {
                let mut buf = [0u16; 2];
                for u in c.encode_utf16(&mut buf) {
                    let _ = write!(out, "\\u{u:04x}");
                }
            }
            c => out.push(c),
        }
    }
    out.push('"');
}

/// `json.loads(v)` for a value that starts and ends with `"`: one JSON string and nothing after it.
pub fn json_string(v: &str) -> Option<String> {
    let mut it = v.chars().peekable();
    if it.next()? != '"' {
        return None;
    }
    let mut out = String::new();
    loop {
        let c = it.next()?;
        match c {
            '"' => break,
            '\\' => match it.next()? {
                '"' => out.push('"'),
                '\\' => out.push('\\'),
                '/' => out.push('/'),
                'b' => out.push('\x08'),
                'f' => out.push('\x0c'),
                'n' => out.push('\n'),
                'r' => out.push('\r'),
                't' => out.push('\t'),
                'u' => {
                    let hi = hex4(&mut it)?;
                    if (0xd800..0xdc00).contains(&hi) {
                        let mut look = it.clone();
                        if look.next() == Some('\\') && look.next() == Some('u') {
                            let lo = hex4(&mut look)?;
                            if (0xdc00..0xe000).contains(&lo) {
                                it = look;
                                let n = 0x10000 + ((hi - 0xd800) << 10) + (lo - 0xdc00);
                                out.push(char::from_u32(n)?);
                                continue;
                            }
                        }
                        out.push('\u{fffd}');
                    } else {
                        out.push(char::from_u32(hi).unwrap_or('\u{fffd}'));
                    }
                }
                _ => return None,
            },
            c if (c as u32) < 0x20 => return None,
            c => out.push(c),
        }
    }
    // json.loads allows trailing JSON whitespace only.
    if it.all(|c| matches!(c, ' ' | '\t' | '\n' | '\r')) {
        Some(out)
    } else {
        None
    }
}

fn hex4(it: &mut std::iter::Peekable<std::str::Chars<'_>>) -> Option<u32> {
    let mut n = 0;
    for _ in 0..4 {
        n = n * 16 + it.next()?.to_digit(16)?;
    }
    Some(n)
}

// ---- files and paths --------------------------------------------------------------------------

/// `Path.read_text(errors=...)`: decode, then universal newlines (`\r\n` and `\r` become `\n`).
pub fn read_text(path: &Path, lossy: bool) -> std::io::Result<String> {
    let bytes = std::fs::read(path)?;
    let text = if lossy {
        String::from_utf8_lossy(&bytes).into_owned()
    } else {
        String::from_utf8(bytes)
            .map_err(|e| std::io::Error::new(std::io::ErrorKind::InvalidData, e))?
    };
    Ok(if text.contains('\r') {
        text.replace("\r\n", "\n").replace('\r', "\n")
    } else {
        text
    })
}

pub fn home() -> String {
    let h = std::env::var("HOME").unwrap_or_default();
    let h = h.trim_end_matches('/');
    if h.is_empty() { "/".into() } else { h.into() }
}

/// `os.path.expanduser`
pub fn expanduser(p: &str) -> String {
    if !p.starts_with('~') {
        return p.to_string();
    }
    let i = p[1..].find('/').map_or(p.len(), |i| i + 1);
    let userhome = if i == 1 {
        match std::env::var("HOME") {
            Ok(h) => h,
            Err(_) => match pw_dir(None) {
                Some(h) => h,
                None => return p.to_string(),
            },
        }
    } else {
        match pw_dir(Some(&p[1..i])) {
            Some(h) => h,
            None => return p.to_string(),
        }
    };
    let out = format!("{}{}", userhome.trim_end_matches('/'), &p[i..]);
    if out.is_empty() { "/".into() } else { out }
}

fn pw_dir(name: Option<&str>) -> Option<String> {
    // SAFETY: getpwnam/getpwuid return a pointer into static storage or null; we copy out at once.
    unsafe {
        let pw = match name {
            Some(n) => {
                let c = std::ffi::CString::new(n).ok()?;
                libc::getpwnam(c.as_ptr())
            }
            None => libc::getpwuid(libc::getuid()),
        };
        if pw.is_null() || (*pw).pw_dir.is_null() {
            return None;
        }
        Some(
            std::ffi::CStr::from_ptr((*pw).pw_dir)
                .to_string_lossy()
                .into_owned(),
        )
    }
}

fn pjoin(a: &str, b: &str) -> String {
    if b.starts_with('/') || a.is_empty() {
        b.to_string()
    } else if a.ends_with('/') {
        format!("{a}{b}")
    } else {
        format!("{a}/{b}")
    }
}

fn psplit(p: &str) -> (String, String) {
    let i = p.rfind('/').map_or(0, |i| i + 1);
    let (head, tail) = (&p[..i], &p[i..]);
    let head = if !head.is_empty() && head.chars().any(|c| c != '/') {
        head.trim_end_matches('/')
    } else {
        head
    };
    (head.to_string(), tail.to_string())
}

/// `posixpath.normpath`
pub fn normpath(p: &str) -> String {
    if p.is_empty() {
        return ".".into();
    }
    let initial = if p.starts_with('/') {
        if p.starts_with("//") && !p.starts_with("///") {
            2
        } else {
            1
        }
    } else {
        0
    };
    let mut comps: Vec<&str> = Vec::new();
    for c in p.split('/') {
        if c.is_empty() || c == "." {
            continue;
        }
        if c != ".." || (initial == 0 && comps.is_empty()) || comps.last() == Some(&"..") {
            comps.push(c);
        } else if !comps.is_empty() {
            comps.pop();
        }
    }
    let out = "/".repeat(initial) + &comps.join("/");
    if out.is_empty() { ".".into() } else { out }
}

/// `os.path.realpath(p)` (strict=False), then made absolute.
pub fn realpath(p: &str) -> String {
    let mut seen = std::collections::HashMap::new();
    let (path, _) = join_real(String::new(), p, &mut seen);
    let abs = if path.starts_with('/') {
        path
    } else {
        let cwd = std::env::current_dir()
            .map(|d| d.to_string_lossy().into_owned())
            .unwrap_or_default();
        pjoin(&cwd, &path)
    };
    normpath(&abs)
}

fn join_real(
    mut path: String,
    rest: &str,
    seen: &mut std::collections::HashMap<String, Option<String>>,
) -> (String, bool) {
    let mut rest = rest;
    if rest.starts_with('/') {
        rest = &rest[1..];
        path = "/".into();
    }
    while !rest.is_empty() {
        let (name, r) = rest.split_once('/').unwrap_or((rest, ""));
        rest = r;
        if name.is_empty() || name == "." {
            continue;
        }
        if name == ".." {
            if path.is_empty() {
                path = "..".into();
            } else {
                let (head, tail) = psplit(&path);
                path = if tail == ".." {
                    pjoin(&pjoin(&head, ".."), "..")
                } else {
                    head
                };
            }
            continue;
        }
        let newpath = pjoin(&path, name);
        let is_link = std::fs::symlink_metadata(&newpath)
            .map(|m| m.file_type().is_symlink())
            .unwrap_or(false);
        if !is_link {
            path = newpath;
            continue;
        }
        if let Some(known) = seen.get(&newpath) {
            match known {
                Some(p) => {
                    path = p.clone();
                    continue;
                }
                None => return (pjoin(&newpath, rest), false),
            }
        }
        seen.insert(newpath.clone(), None);
        let target = match std::fs::read_link(&newpath) {
            Ok(t) => t.to_string_lossy().into_owned(),
            Err(_) => {
                path = newpath;
                continue;
            }
        };
        let (p, ok) = join_real(path, &target, seen);
        if !ok {
            return (pjoin(&p, rest), false);
        }
        seen.insert(newpath, Some(p.clone()));
        path = p;
    }
    (path, true)
}

/// `str(Path(p))`: collapse repeated slashes and `.` parts, drop a trailing slash.
pub fn path_str(p: &str) -> String {
    if p.is_empty() {
        return ".".into();
    }
    let initial = if p.starts_with("//") && !p.starts_with("///") {
        "//"
    } else if p.starts_with('/') {
        "/"
    } else {
        ""
    };
    let parts: Vec<&str> = p
        .split('/')
        .filter(|c| !c.is_empty() && *c != ".")
        .collect();
    let out = format!("{initial}{}", parts.join("/"));
    if out.is_empty() { ".".into() } else { out }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn splitlines_like_python() {
        assert_eq!(splitlines("a\r\nb\rc\n"), ["a", "b", "c"]);
        assert_eq!(splitlines(""), Vec::<&str>::new());
        assert_eq!(splitlines("\n\nx"), ["", "", "x"]);
    }

    #[test]
    fn json_like_python() {
        let v = J::Obj(vec![("a", J::Arr(vec![])), ("b", J::strs(&["é\n"]))]);
        assert_eq!(
            dumps_pretty(&v),
            "{\n  \"a\": [],\n  \"b\": [\n    \"é\\n\"\n  ]\n}"
        );
        assert_eq!(dumps_ascii(&J::s("é😀")), "\"\\u00e9\\ud83d\\ude00\"");
        assert_eq!(json_string("\"a\\u00e9\""), Some("aé".into()));
        assert_eq!(json_string("\"a\" \"b\""), None);
    }

    #[test]
    fn paths_like_python() {
        assert_eq!(normpath("/a/../../b/./c/"), "/b/c");
        assert_eq!(normpath("a/../.."), "..");
        assert_eq!(path_str("/x//y/"), "/x/y");
        assert_eq!(repr_list(&["a".into(), "b'c".into()]), "['a', \"b'c\"]");
    }
}
