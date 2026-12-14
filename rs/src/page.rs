//! Pages: wiki.py's frontmatter subset (`parse_frontmatter`, `_scalar`, the csv list form), the
//! `Page` properties, and `load_pages` with the read side of `.git/page-cache.json`.

use crate::json::{self, V};
use crate::py::{self, J};
use std::path::{Path, PathBuf};
use std::sync::OnceLock;

#[derive(Clone, Debug, PartialEq)]
pub enum MV {
    S(String),
    L(Vec<String>),
}

impl MV {
    /// `str(v)`
    pub fn str(&self) -> String {
        match self {
            MV::S(s) => s.clone(),
            MV::L(l) => py::repr_list(l),
        }
    }
    /// Python truthiness of a frontmatter value.
    pub fn truthy(&self) -> bool {
        match self {
            MV::S(s) => !s.is_empty(),
            MV::L(l) => !l.is_empty(),
        }
    }
    pub fn json(&self) -> J {
        match self {
            MV::S(s) => J::s(s),
            MV::L(l) => J::strs(l),
        }
    }
}

pub type Meta = Vec<(String, MV)>;

pub fn get<'a>(meta: &'a Meta, key: &str) -> Option<&'a MV> {
    meta.iter().find(|(k, _)| k == key).map(|(_, v)| v)
}

/// `str(meta.get(key) or "")`
pub fn get_str(meta: &Meta, key: &str) -> String {
    match get(meta, key) {
        Some(v) if v.truthy() => v.str(),
        _ => String::new(),
    }
}

fn set(meta: &mut Meta, key: &str, v: MV) {
    match meta.iter_mut().find(|(k, _)| k == key) {
        Some(slot) => slot.1 = v,
        None => meta.push((key.to_string(), v)),
    }
}

/// `FM.match(text)`: `\A---[ \t]*\n(.*?)\n---[ \t]*(?:\n|\Z)` with DOTALL, as (group start, group end, match end).
pub fn fm_match(text: &str) -> Option<(usize, usize, usize)> {
    let rest = text.strip_prefix("---")?;
    let rest_t = rest.trim_start_matches([' ', '\t']);
    let gs = text.len() - rest_t.len() + 1;
    if !rest_t.starts_with('\n') {
        return None;
    }
    let mut from = gs;
    while let Some(off) = text.get(from..)?.find("\n---") {
        let q = from + off;
        let after = &text[q + 4..];
        let tail = after.trim_start_matches([' ', '\t']);
        let at = text.len() - tail.len();
        if tail.is_empty() {
            return Some((gs, q, at));
        }
        if tail.starts_with('\n') {
            return Some((gs, q, at + 1));
        }
        from = q + 1;
    }
    None
}

/// `^\s*-\s+(.*?)\s*$`
fn match_item(line: &str) -> Option<&str> {
    let rest = py::lstrip(line).strip_prefix('-')?;
    if !rest.starts_with(py::is_space) {
        return None;
    }
    Some(py::strip(rest))
}

/// `^([A-Za-z_][\w-]*):(?:\s+(.*))?$`: the key and the stripped value.
fn match_kv(line: &str) -> Option<(&str, &str)> {
    let mut cs = line.char_indices();
    let (_, first) = cs.next()?;
    if !(first.is_ascii_alphabetic() || first == '_') {
        return None;
    }
    for (i, c) in cs {
        if c == ':' {
            let rest = &line[i + 1..];
            if !rest.is_empty() && !rest.starts_with(py::is_space) {
                return None;
            }
            return Some((&line[..i], py::strip(rest)));
        }
        if !(c.is_alphanumeric() || c == '_' || c == '-') {
            return None;
        }
    }
    None
}

/// `_scalar`
fn scalar(v: &str) -> String {
    let v = py::strip(v);
    let n = v.chars().count();
    if n >= 2 && v.starts_with('"') && v.ends_with('"') {
        return py::json_string(v).unwrap_or_else(|| v[1..v.len() - 1].to_string());
    }
    if n >= 2 && v.starts_with('\'') && v.ends_with('\'') {
        return v[1..v.len() - 1].replace("''", "'");
    }
    v.to_string()
}

/// `next(csv.reader([inner], skipinitialspace=True))` with the default dialect.
fn csv_fields(inner: &str) -> Vec<String> {
    #[derive(PartialEq)]
    enum St {
        Start,
        Field,
        Quoted,
        QuoteInQuoted,
    }
    let (mut fields, mut field, mut st) = (Vec::new(), String::new(), St::Start);
    for c in inner.chars() {
        match st {
            St::Start => match c {
                '"' => st = St::Quoted,
                ' ' => {}
                ',' => fields.push(std::mem::take(&mut field)),
                c => {
                    field.push(c);
                    st = St::Field;
                }
            },
            St::Field => {
                if c == ',' {
                    fields.push(std::mem::take(&mut field));
                    st = St::Start;
                } else {
                    field.push(c);
                }
            }
            St::Quoted => {
                if c == '"' {
                    st = St::QuoteInQuoted;
                } else {
                    field.push(c);
                }
            }
            St::QuoteInQuoted => match c {
                '"' => {
                    field.push('"');
                    st = St::Quoted;
                }
                ',' => {
                    fields.push(std::mem::take(&mut field));
                    st = St::Start;
                }
                c => {
                    field.push(c);
                    st = St::Field;
                }
            },
        }
    }
    fields.push(field);
    fields
}

/// `parse_frontmatter(text)` -> (meta, body start, errors)
pub fn parse_frontmatter(text: &str) -> (Meta, usize, Vec<String>) {
    let Some((gs, ge, end)) = fm_match(text) else {
        return (Meta::new(), 0, vec!["no frontmatter block".into()]);
    };
    let (mut meta, mut errors, mut key): (Meta, Vec<String>, Option<String>) =
        (Meta::new(), Vec::new(), None);
    for line in py::splitlines(&text[gs..ge]) {
        if py::strip(line).is_empty() || py::lstrip(line).starts_with('#') {
            continue;
        }
        if let (Some(item), Some(k)) = (match_item(line), key.as_deref())
            && let Some((_, MV::L(list))) = meta.iter_mut().find(|(mk, _)| mk == k)
        {
            list.push(scalar(item));
            continue;
        }
        let Some((k, v)) = match_kv(line) else {
            errors.push(format!(
                "unparsed frontmatter line: {}",
                py::take(py::strip(line), 60)
            ));
            continue;
        };
        key = Some(k.to_string());
        let v = if v.starts_with('#') { "" } else { v };
        let value = if v.is_empty() {
            MV::L(Vec::new())
        } else if v.starts_with('[') && v.ends_with(']') {
            let inner = if v.len() >= 2 {
                py::strip(&v[1..v.len() - 1])
            } else {
                ""
            };
            MV::L(if inner.is_empty() {
                Vec::new()
            } else {
                csv_fields(inner).iter().map(|f| scalar(f)).collect()
            })
        } else {
            MV::S(scalar(v))
        };
        set(&mut meta, k, value);
    }
    (meta, end, errors)
}

// ---- Page ---------------------------------------------------------------------------------------

pub struct Page {
    pub slug: String,
    pub path: PathBuf,
    pub meta: Meta,
    text: OnceLock<String>,
}

pub enum Scope {
    None,
    Global,
    Paths(Vec<String>),
}

impl Page {
    fn parsed(path: PathBuf, slug: String) -> Option<Page> {
        let text = py::read_text(&path, true).ok()?;
        let (meta, _, _) = parse_frontmatter(&text);
        let cell = OnceLock::new();
        let _ = cell.set(text);
        Some(Page {
            slug,
            path,
            meta,
            text: cell,
        })
    }

    pub fn text(&self) -> &str {
        self.text
            .get_or_init(|| py::read_text(&self.path, true).unwrap_or_default())
    }

    pub fn body(&self) -> &str {
        let t = self.text();
        match fm_match(t) {
            Some((_, _, end)) => &t[end..],
            None => t,
        }
    }

    pub fn title(&self) -> String {
        match get(&self.meta, "title") {
            Some(v) if v.truthy() => v.str(),
            _ => self.slug.clone(),
        }
    }

    pub fn summary(&self) -> String {
        py::squash(&get_str(&self.meta, "summary"))
    }

    pub fn kind(&self) -> String {
        get_str(&self.meta, "kind").to_lowercase()
    }

    pub fn tags(&self) -> Vec<String> {
        as_list(get(&self.meta, "tags"))
            .iter()
            .map(|t| t.to_lowercase())
            .collect()
    }

    pub fn gated(&self) -> String {
        match get(&self.meta, "gated") {
            Some(MV::L(l)) => py::strip(&l.join(" ")).to_string(),
            Some(v) if v.truthy() => py::strip(&v.str()).to_string(),
            _ => String::new(),
        }
    }

    pub fn scope(&self) -> Scope {
        match get(&self.meta, "scope") {
            None => Scope::None,
            Some(v) if !v.truthy() => Scope::None,
            Some(MV::S(s)) if s == "global" => Scope::Global,
            Some(MV::L(l)) if l.len() == 1 && l[0] == "global" => Scope::Global,
            Some(v) => Scope::Paths(
                as_list(Some(v))
                    .iter()
                    .map(|x| {
                        let e = py::expanduser(x);
                        let t = e.trim_end_matches('/');
                        if t.is_empty() {
                            "/".to_string()
                        } else {
                            t.to_string()
                        }
                    })
                    .collect(),
            ),
        }
    }

    pub fn is_global(&self) -> bool {
        matches!(self.scope(), Scope::None | Scope::Global)
    }

    pub fn links(&self) -> Vec<String> {
        links(self.body())
            .into_iter()
            .map(|t| link_target(&t))
            .collect()
    }

    pub fn index_line(&self) -> String {
        let gated = self.gated();
        if !gated.is_empty() {
            return format!("- [[{}]] — DO NOT READ UNLESS {gated}", self.slug);
        }
        let s = self.summary();
        format!(
            "- [[{}]] — {}",
            self.slug,
            if s.is_empty() { "(no summary)" } else { &s }
        )
    }

    pub fn json(&self) -> J {
        J::Obj(vec![
            ("slug", J::s(&self.slug)),
            ("address", J::Str(address(&self.slug))),
            (
                "meta",
                J::Map(
                    self.meta
                        .iter()
                        .map(|(k, v)| (k.clone(), v.json()))
                        .collect(),
                ),
            ),
            ("body", J::s(self.body())),
            ("gated", J::opt(&self.gated())),
        ])
    }
}

/// `as_list(v)`
pub fn as_list(v: Option<&MV>) -> Vec<String> {
    match v {
        None => Vec::new(),
        Some(MV::S(s)) if s.is_empty() => Vec::new(),
        Some(MV::S(s)) => vec![s.clone()],
        Some(MV::L(l)) => l.clone(),
    }
}

/// `LINK.findall(text)`: `\[\[([^\]|#\n]+)(?:[#|][^\]\n]*)?\]\]`, group 1.
pub fn links(text: &str) -> Vec<String> {
    let b = text.as_bytes();
    let mut out = Vec::new();
    let mut i = 0;
    while let Some(off) = text[i..].find("[[") {
        let start = i + off;
        let mut j = start + 2;
        while j < b.len() && !matches!(b[j], b']' | b'|' | b'#' | b'\n') {
            j += 1;
        }
        if j > start + 2 {
            let g = j;
            let mut k = j;
            if k < b.len() && matches!(b[k], b'#' | b'|') {
                k += 1;
                while k < b.len() && !matches!(b[k], b']' | b'\n') {
                    k += 1;
                }
            }
            if b[k..].starts_with(b"]]") {
                out.push(text[start + 2..g].to_string());
                i = k + 2;
                continue;
            }
        }
        i = start + 1;
    }
    out
}

pub const WIKI_SCHEME: &str = "wiki://";

/// `link_target(t)`
pub fn link_target(t: &str) -> String {
    let mut t = py::strip(t).to_string();
    if let Some(rest) = t.strip_prefix(WIKI_SCHEME) {
        t = rest
            .split('#')
            .next()
            .unwrap_or("")
            .trim_matches('/')
            .to_string();
    }
    match t.strip_suffix(".md") {
        Some(s) => s.to_string(),
        None => t,
    }
}

pub fn address(slug: &str) -> String {
    format!("{WIKI_SCHEME}{slug}")
}

/// `Path.stem`
fn stem(name: &str) -> &str {
    match name.rfind('.') {
        Some(i) if i > 0 && i < name.len() - 1 => &name[..i],
        _ => name,
    }
}

/// Run `f` over `items` on up to 8 scoped threads, results in input order.
pub fn par_map<T: Sync, R: Send>(items: &[T], f: impl Fn(&T) -> R + Sync) -> Vec<R> {
    let threads = std::thread::available_parallelism()
        .map_or(4, |n| n.get())
        .min(8);
    if items.len() < 64 || threads < 2 {
        return items.iter().map(&f).collect();
    }
    let size = items.len().div_ceil(threads);
    std::thread::scope(|s| {
        let handles: Vec<_> = items
            .chunks(size)
            .map(|c| s.spawn(|| c.iter().map(&f).collect::<Vec<R>>()))
            .collect();
        handles
            .into_iter()
            .flat_map(|h| h.join().unwrap_or_default())
            .collect()
    })
}

/// The `*.md` file names under pages/, sorted (pathlib's `sorted(root.glob("*.md"))`).
fn page_names(root: &Path) -> Vec<String> {
    let Ok(rd) = std::fs::read_dir(root) else {
        return Vec::new();
    };
    let mut names: Vec<String> = rd
        .filter_map(|e| e.ok())
        .map(|e| e.file_name().to_string_lossy().into_owned())
        .filter(|n| n.ends_with(".md"))
        .collect();
    names.sort();
    names
}

/// Only the pages named by `slugs`, parsed from their files: what `wiki read` needs, without the
/// page cache or a stat of every page. The cache holds this same frontmatter while its signature matches.
pub fn load_named(wiki: &Path, slugs: &[String]) -> Vec<Page> {
    let root = wiki.join("pages");
    page_names(&root)
        .into_iter()
        .filter(|n| slugs.iter().any(|s| s == stem(n)))
        .filter_map(|n| Page::parsed(root.join(&n), stem(&n).to_string()))
        .collect()
}

/// `load_pages()`: every `*.md` under pages/, in name order. Frontmatter comes from the page cache when
/// the file's (mtime_ns, ctime_ns, size) still match it, as in wiki.py; the cache is never written here.
/// `with_text` reads every page's text up front, in parallel (search and backlinks read them all).
pub fn load_pages(wiki: &Path, with_text: bool) -> Vec<Page> {
    let root = wiki.join("pages");
    let names = page_names(&root);
    let use_cache = wiki.join(".git").is_dir();
    let raw = if use_cache {
        std::fs::read_to_string(wiki.join(".git/page-cache.json")).ok()
    } else {
        None
    };
    let cache_doc = raw.as_deref().and_then(|r| read_cache(r, &root));
    let cache: std::collections::HashMap<&str, &V> =
        match cache_doc.as_ref().and_then(|d| d.get("pages")) {
            Some(V::Obj(items)) => items.iter().map(|(k, v)| (k.as_ref(), v)).collect(),
            _ => Default::default(),
        };
    let load = |name: &String| -> Option<Page> {
        let path = root.join(name);
        let slug = stem(name).to_string();
        if !use_cache {
            return Page::parsed(path, slug);
        }
        let st = std::fs::metadata(&path).ok()?;
        match cache.get(name.as_str()).and_then(|h| cached_meta(h, &st)) {
            Some(meta) => {
                let page = Page {
                    slug,
                    path,
                    meta,
                    text: OnceLock::new(),
                };
                if with_text {
                    page.text();
                }
                Some(page)
            }
            None => Page::parsed(path, slug),
        }
    };
    par_map(&names, load).into_iter().flatten().collect()
}

/// The page cache document, when its version and root match this wiki.
fn read_cache<'a>(raw: &'a str, root: &Path) -> Option<V<'a>> {
    let doc = json::loads(raw)?;
    let version_ok = matches!(doc.get("version"), Some(V::Int(1)));
    if !version_ok || doc.get("root")?.as_str()? != root.to_string_lossy() {
        return None;
    }
    matches!(doc.get("pages"), Some(V::Obj(_))).then_some(doc)
}

fn cached_meta(hit: &V, st: &std::fs::Metadata) -> Option<Meta> {
    use std::os::unix::fs::MetadataExt;
    let Some(V::Arr(sig)) = hit.get("sig") else {
        return None;
    };
    let want = [
        st.mtime() as i128 * 1_000_000_000 + st.mtime_nsec() as i128,
        st.ctime() as i128 * 1_000_000_000 + st.ctime_nsec() as i128,
        st.size() as i128,
    ];
    if sig.len() != 3
        || sig
            .iter()
            .zip(want)
            .any(|(a, b)| !matches!(a, V::Int(n) if *n == b))
    {
        return None;
    }
    let Some(V::Obj(items)) = hit.get("meta") else {
        return None;
    };
    let mut meta = Meta::new();
    for (k, v) in items {
        let mv = match v {
            V::Str(s) => MV::S(s.to_string()),
            V::Arr(a) => MV::L(
                a.iter()
                    .map(|x| x.as_str().map(str::to_string))
                    .collect::<Option<_>>()?,
            ),
            _ => return None,
        };
        meta.push((k.to_string(), mv));
    }
    Some(meta)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn frontmatter() {
        let t = "---\ntitle: \"A \\\"b\\\"\"\ntags: [x, 'y z', \"q,r\"]\nscope:\n  - ~/p/\nbad line\n---\nbody\n";
        let (m, end, errs) = parse_frontmatter(t);
        assert_eq!(&t[end..], "body\n");
        assert_eq!(get(&m, "title"), Some(&MV::S("A \"b\"".into())));
        assert_eq!(
            get(&m, "tags"),
            Some(&MV::L(vec!["x".into(), "y z".into(), "q,r".into()]))
        );
        assert_eq!(get(&m, "scope"), Some(&MV::L(vec!["~/p/".into()])));
        assert_eq!(errs, ["unparsed frontmatter line: bad line"]);
        assert!(fm_match("---\n---\n").is_none());
        assert_eq!(fm_match("---\nx\n---"), Some((4, 5, 9)));
    }

    #[test]
    fn link_scan() {
        assert_eq!(
            links("[[a]] [[b|c]] [[d#e]] [[]] [[f\n]] [[g]"),
            ["a", "b", "d"]
        );
        assert_eq!(link_target(" wiki://x/#y "), "x");
    }
}
