//! Read-only data loader for a wiki-memory store (`pages/*.md` and `inbox/*.md`).
//!
//! Matches `wiki.py` / `rs/src/page.rs` frontmatter and `[[wikilink]]` syntax,
//! computes outgoing links, incoming backlinks, heading outlines, gated filtering,
//! and ranked fuzzy search.

use std::collections::{HashMap, HashSet};
use std::fs;
use std::path::{Path, PathBuf};

#[derive(Clone, Debug, PartialEq, Eq)]
pub enum MetaVal {
    Scalar(String),
    List(Vec<String>),
}

impl MetaVal {
    pub fn as_str(&self) -> String {
        match self {
            MetaVal::Scalar(s) => s.clone(),
            MetaVal::List(l) => l.join(", "),
        }
    }

    pub fn as_list(&self) -> Vec<String> {
        match self {
            MetaVal::Scalar(s) if s.is_empty() => Vec::new(),
            MetaVal::Scalar(s) => vec![s.clone()],
            MetaVal::List(l) => l.clone(),
        }
    }

    pub fn is_truthy(&self) -> bool {
        match self {
            MetaVal::Scalar(s) => !s.is_empty(),
            MetaVal::List(l) => !l.is_empty(),
        }
    }
}

pub type Meta = Vec<(String, MetaVal)>;

pub fn meta_get<'a>(meta: &'a Meta, key: &str) -> Option<&'a MetaVal> {
    meta.iter().find(|(k, _)| k == key).map(|(_, v)| v)
}

pub fn meta_str(meta: &Meta, key: &str) -> String {
    match meta_get(meta, key) {
        Some(v) if v.is_truthy() => v.as_str(),
        _ => String::new(),
    }
}

pub fn meta_list(meta: &Meta, key: &str) -> Vec<String> {
    match meta_get(meta, key) {
        Some(v) => v.as_list(),
        None => Vec::new(),
    }
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Heading {
    pub level: u8,
    pub text: String,
    /// 0-based source line index in `body`.
    pub source_line: usize,
}

#[derive(Clone, Debug)]
pub struct WikiPage {
    pub slug: String,
    pub is_inbox: bool,
    pub title: String,
    pub summary: String,
    /// Normalized kind: project | tool | machine | topic | feedback | user | inbox | other
    pub kind: String,
    /// For inbox notes, the note `type` (e.g. project, reference, feedback, user).
    pub note_type: String,
    pub updated: String,
    pub scope: Vec<String>,
    pub tags: Vec<String>,
    pub sources: Vec<String>,
    pub host: String,
    pub gated: Option<String>,
    pub body: String,
    /// Deduplicated outgoing `[[slug]]` targets in order of appearance.
    pub links: Vec<String>,
    /// Headings extracted from `body` (skipping fenced code blocks).
    pub headings: Vec<Heading>,
}

impl WikiPage {
    pub fn is_gated(&self) -> bool {
        self.gated.as_ref().is_some_and(|g| !g.is_empty())
    }
}

#[derive(Clone, Debug, Default)]
pub struct WikiStore {
    pub pages: Vec<WikiPage>,
    /// slug -> index in `pages`
    pub by_slug: HashMap<String, usize>,
    /// target slug -> sorted list of source slugs that link to it
    pub backlinks: HashMap<String, Vec<String>>,
    pub total_pages: usize,
    pub total_inbox: usize,
    pub total_gated: usize,
}

impl WikiStore {
    pub fn load(root: impl AsRef<Path>) -> Self {
        let root = root.as_ref().to_path_buf();
        let mut pages = Vec::new();
        let mut total_pages = 0usize;
        let mut total_inbox = 0usize;
        let mut total_gated = 0usize;

        let pages_dir = root.join("pages");
        for path in sorted_md_files(&pages_dir) {
            if let Some(page) = load_page_file(&path, false) {
                total_pages += 1;
                if page.is_gated() {
                    total_gated += 1;
                }
                pages.push(page);
            }
        }

        let inbox_dir = root.join("inbox");
        let mut inbox_pages = Vec::new();
        for path in sorted_md_files(&inbox_dir) {
            if let Some(page) = load_page_file(&path, true) {
                total_inbox += 1;
                if page.is_gated() {
                    total_gated += 1;
                }
                inbox_pages.push(page);
            }
        }
        // Newest inbox notes first.
        inbox_pages.sort_by(|a, b| b.updated.cmp(&a.updated).then_with(|| b.slug.cmp(&a.slug)));
        pages.extend(inbox_pages);

        let mut store = Self {
            pages,
            by_slug: HashMap::new(),
            backlinks: HashMap::new(),
            total_pages,
            total_inbox,
            total_gated,
        };
        store.rebuild_indices();
        store
    }

    pub fn rebuild_indices(&mut self) {
        self.by_slug.clear();
        self.backlinks.clear();
        for (i, p) in self.pages.iter().enumerate() {
            self.by_slug.insert(p.slug.clone(), i);
        }
        for p in &self.pages {
            for target in &p.links {
                if target != &p.slug {
                    self.backlinks
                        .entry(target.clone())
                        .or_default()
                        .push(p.slug.clone());
                }
            }
        }
        for list in self.backlinks.values_mut() {
            list.sort();
            list.dedup();
        }
    }

    pub fn get(&self, slug: &str) -> Option<&WikiPage> {
        self.by_slug.get(slug).map(|&i| &self.pages[i])
    }

    /// Backlinks to `slug`, respecting `show_gated`.
    pub fn visible_backlinks(&self, slug: &str, show_gated: bool) -> Vec<String> {
        let Some(list) = self.backlinks.get(slug) else {
            return Vec::new();
        };
        list.iter()
            .filter(|s| {
                self.get(s)
                    .map(|p| show_gated || !p.is_gated())
                    .unwrap_or(false)
            })
            .cloned()
            .collect()
    }

    /// Outgoing links of `slug`, hiding targets that are gated when `!show_gated`.
    pub fn visible_links(&self, slug: &str, show_gated: bool) -> Vec<(String, bool)> {
        let Some(page) = self.get(slug) else {
            return Vec::new();
        };
        page.links
            .iter()
            .filter_map(|target| match self.get(target) {
                Some(p) if !show_gated && p.is_gated() => None,
                Some(_) => Some((target.clone(), true)),
                None => Some((target.clone(), false)),
            })
            .collect()
    }

    /// Filter pages by kind, gated flag, and optional search query.
    /// Returns indices into `self.pages` ordered by relevance (when searching) or
    /// updated date desc / slug asc (when browsing).
    pub fn filter(&self, kind: KindFilter, show_gated: bool, query: &str) -> Vec<usize> {
        let q = query.trim().to_lowercase();
        let mut scored: Vec<(i32, usize)> = self
            .pages
            .iter()
            .enumerate()
            .filter(|(_, p)| show_gated || !p.is_gated())
            .filter(|(_, p)| kind.matches(p))
            .filter_map(|(idx, p)| {
                if q.is_empty() {
                    Some((0, idx))
                } else {
                    search_score(p, &q).map(|score| (score, idx))
                }
            })
            .collect();

        if q.is_empty() {
            scored.sort_by(|(_, a), (_, b)| {
                let pa = &self.pages[*a];
                let pb = &self.pages[*b];
                // Pages before inbox in "All" view, then updated desc, then slug asc.
                pa.is_inbox
                    .cmp(&pb.is_inbox)
                    .then_with(|| pb.updated.cmp(&pa.updated))
                    .then_with(|| pa.slug.cmp(&pb.slug))
            });
        } else {
            scored.sort_by(|(sa, a), (sb, b)| {
                sb.cmp(sa)
                    .then_with(|| self.pages[*b].updated.cmp(&self.pages[*a].updated))
                    .then_with(|| self.pages[*a].slug.cmp(&self.pages[*b].slug))
            });
        }

        scored.into_iter().map(|(_, i)| i).collect()
    }
}

#[derive(Clone, Copy, PartialEq, Eq, Debug, Default)]
pub enum KindFilter {
    #[default]
    All,
    Project,
    Tool,
    Machine,
    Topic,
    Feedback,
    User,
    Inbox,
}

impl KindFilter {
    pub const ALL: [KindFilter; 8] = [
        KindFilter::All,
        KindFilter::Project,
        KindFilter::Tool,
        KindFilter::Machine,
        KindFilter::Topic,
        KindFilter::Feedback,
        KindFilter::User,
        KindFilter::Inbox,
    ];

    pub const fn label(self) -> &'static str {
        match self {
            KindFilter::All => "All",
            KindFilter::Project => "project",
            KindFilter::Tool => "tool",
            KindFilter::Machine => "machine",
            KindFilter::Topic => "topic",
            KindFilter::Feedback => "feedback",
            KindFilter::User => "user",
            KindFilter::Inbox => "inbox",
        }
    }

    pub const fn short(self) -> &'static str {
        match self {
            KindFilter::All => "All",
            KindFilter::Project => "prj",
            KindFilter::Tool => "tol",
            KindFilter::Machine => "mch",
            KindFilter::Topic => "top",
            KindFilter::Feedback => "fbk",
            KindFilter::User => "usr",
            KindFilter::Inbox => "inb",
        }
    }

    pub fn next(self) -> Self {
        let i = Self::ALL.iter().position(|&k| k == self).unwrap_or(0);
        Self::ALL[(i + 1) % Self::ALL.len()]
    }

    pub fn prev(self) -> Self {
        let i = Self::ALL.iter().position(|&k| k == self).unwrap_or(0);
        Self::ALL[(i + Self::ALL.len() - 1) % Self::ALL.len()]
    }

    pub fn matches(self, page: &WikiPage) -> bool {
        match self {
            KindFilter::All => true,
            KindFilter::Inbox => page.is_inbox,
            KindFilter::Project => !page.is_inbox && page.kind == "project",
            KindFilter::Tool => !page.is_inbox && page.kind == "tool",
            KindFilter::Machine => !page.is_inbox && page.kind == "machine",
            KindFilter::Topic => !page.is_inbox && page.kind == "topic",
            KindFilter::Feedback => !page.is_inbox && page.kind == "feedback",
            KindFilter::User => !page.is_inbox && page.kind == "user",
        }
    }
}

/// A `WIKI_*` setting as wiki.py reads it: the environment variable when set, else the same
/// `KEY=VALUE` line in `$WIKI_CONFIG/env` (default `~/.config/wiki-memory/env`), one matching pair
/// of outer quotes stripped.
pub fn setting(key: &str) -> Option<String> {
    if let Ok(v) = std::env::var(key) {
        return Some(v);
    }
    let config = match std::env::var("WIKI_CONFIG") {
        Ok(v) if !v.is_empty() => expand_tilde(&v),
        _ => PathBuf::from(std::env::var("HOME").ok()?).join(".config/wiki-memory"),
    };
    let text = std::fs::read_to_string(config.join("env")).ok()?;
    text.lines().find_map(|line| {
        let (k, v) = line.trim().split_once('=')?;
        if !k.starts_with("WIKI_") || k.trim() != key {
            return None;
        }
        let v = v.trim();
        let b = v.as_bytes();
        Some(
            if b.len() >= 2 && b[0] == b[b.len() - 1] && (b[0] == b'\'' || b[0] == b'"') {
                &v[1..v.len() - 1]
            } else {
                v
            }
            .to_string(),
        )
    })
}

pub fn default_wiki_home() -> PathBuf {
    if let Some(v) = setting("WIKI_HOME")
        && !v.trim().is_empty()
    {
        return expand_tilde(&v);
    }
    if let Ok(home) = std::env::var("HOME") {
        return PathBuf::from(home).join(".local/share/wiki-memory/wiki");
    }
    PathBuf::from(".local/share/wiki-memory/wiki")
}

fn expand_tilde(p: &str) -> PathBuf {
    let home = std::env::var("HOME");
    match (p.strip_prefix('~'), home) {
        (Some(""), Ok(home)) => PathBuf::from(home),
        (Some(rest), Ok(home)) if rest.starts_with('/') => PathBuf::from(home).join(&rest[1..]),
        _ => PathBuf::from(p),
    }
}

fn sorted_md_files(dir: &Path) -> Vec<PathBuf> {
    let Ok(rd) = fs::read_dir(dir) else {
        return Vec::new();
    };
    let mut paths: Vec<PathBuf> = rd
        .filter_map(|e| {
            let entry = e.ok()?;
            entry.file_type().ok()?.is_file().then(|| entry.path())
        })
        .filter(|p| p.extension().and_then(|s| s.to_str()) == Some("md"))
        .collect();
    paths.sort();
    paths
}

fn load_page_file(path: &Path, is_inbox: bool) -> Option<WikiPage> {
    let text = fs::read_to_string(path).ok()?;
    let stem = path.file_stem()?.to_string_lossy().into_owned();
    let slug = if is_inbox {
        format!("inbox/{stem}")
    } else {
        stem.clone()
    };
    Some(parse_page(slug, &text, is_inbox))
}

pub fn parse_page(slug: String, text: &str, is_inbox: bool) -> WikiPage {
    let (meta, body_start) = parse_frontmatter(text);
    let body = text
        .get(body_start..)
        .unwrap_or("")
        .trim_start_matches('\n');

    let title = {
        let t = meta_str(&meta, "title");
        if t.is_empty() {
            slug.strip_prefix("inbox/").unwrap_or(&slug).to_string()
        } else {
            t
        }
    };
    let summary = squash_ws(&meta_str(&meta, "summary"));
    let note_type = meta_str(&meta, "type").to_lowercase();
    let kind = if is_inbox {
        "inbox".to_string()
    } else {
        let k = meta_str(&meta, "kind").to_lowercase();
        if k.is_empty() { "topic".to_string() } else { k }
    };
    let updated = {
        let u = meta_str(&meta, "updated");
        if !u.is_empty() {
            u
        } else {
            let c = meta_str(&meta, "created");
            c.get(..10).unwrap_or(&c).to_string()
        }
    };
    let scope = {
        let s = meta_list(&meta, "scope");
        if s.is_empty() {
            let cwd = meta_str(&meta, "cwd");
            if cwd.is_empty() { vec![] } else { vec![cwd] }
        } else {
            s
        }
    };
    let tags: Vec<String> = meta_list(&meta, "tags")
        .into_iter()
        .map(|t| t.to_lowercase())
        .collect();
    let sources = meta_list(&meta, "sources");
    let host = meta_str(&meta, "host");
    let gated = {
        let trigger = match meta_get(&meta, "gated") {
            // Python treats any nonempty note list as gated, even [""].
            Some(MetaVal::List(items)) if is_inbox && !items.is_empty() => {
                Some(format!("{items:?}"))
            }
            Some(MetaVal::List(items)) => Some(items.join(" ")),
            Some(MetaVal::Scalar(trigger)) => Some(trigger.clone()),
            None => None,
        };
        trigger.filter(|g| !g.trim().is_empty())
    };

    let links = extract_links_dedup(body);
    let headings = extract_headings(body);

    WikiPage {
        slug,
        is_inbox,
        title,
        summary,
        kind,
        note_type,
        updated,
        scope,
        tags,
        sources,
        host,
        gated,
        body: body.to_string(),
        links,
        headings,
    }
}

// ---- Frontmatter parser (mirrors rs/src/page.rs) ----

fn fm_match(text: &str) -> Option<(usize, usize, usize)> {
    let rest = text.strip_prefix("---")?;
    let rest_t = rest.trim_start_matches([' ', '\t']);
    if !rest_t.starts_with('\n') && !rest_t.starts_with("\r\n") {
        return None;
    }
    let nl_len = if rest_t.starts_with("\r\n") { 2 } else { 1 };
    let gs = text.len() - rest_t.len() + nl_len;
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
        if tail.starts_with("\r\n") {
            return Some((gs, q, at + 2));
        }
        from = q + 1;
    }
    None
}

fn match_item(line: &str) -> Option<&str> {
    let rest = line.trim_start().strip_prefix('-')?;
    if !rest.starts_with(|c: char| c.is_whitespace()) {
        return None;
    }
    Some(rest.trim())
}

fn match_kv(line: &str) -> Option<(&str, &str)> {
    let mut cs = line.char_indices();
    let (_, first) = cs.next()?;
    if !(first.is_ascii_alphabetic() || first == '_') {
        return None;
    }
    for (i, c) in cs {
        if c == ':' {
            let rest = &line[i + 1..];
            if !rest.is_empty() && !rest.starts_with(|ch: char| ch.is_whitespace()) {
                return None;
            }
            return Some((&line[..i], rest.trim()));
        }
        if !(c.is_alphanumeric() || c == '_' || c == '-') {
            return None;
        }
    }
    None
}

fn scalar(v: &str) -> String {
    let v = v.trim();
    if v.len() >= 2 && v.starts_with('"') && v.ends_with('"') {
        let inner = &v[1..v.len() - 1];
        return unescape_double_quoted(inner);
    }
    if v.len() >= 2 && v.starts_with('\'') && v.ends_with('\'') {
        return v[1..v.len() - 1].replace("''", "'");
    }
    v.to_string()
}

fn unescape_double_quoted(s: &str) -> String {
    let mut out = String::with_capacity(s.len());
    let mut chars = s.chars();
    while let Some(c) = chars.next() {
        if c == '\\' {
            match chars.next() {
                Some('"') => out.push('"'),
                Some('\\') => out.push('\\'),
                Some('n') => out.push('\n'),
                Some('t') => out.push('\t'),
                Some(other) => {
                    out.push('\\');
                    out.push(other);
                }
                None => out.push('\\'),
            }
        } else {
            out.push(c);
        }
    }
    out
}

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

pub fn parse_frontmatter(text: &str) -> (Meta, usize) {
    let Some((gs, ge, end)) = fm_match(text) else {
        return (Meta::new(), 0);
    };
    let mut meta: Meta = Meta::new();
    let mut key: Option<String> = None;
    for raw_line in text[gs..ge].lines() {
        let line = raw_line.trim_end_matches('\r');
        if line.trim().is_empty() || line.trim_start().starts_with('#') {
            continue;
        }
        if let (Some(item), Some(k)) = (match_item(line), key.as_deref())
            && let Some((_, MetaVal::List(list))) = meta.iter_mut().find(|(mk, _)| mk == k)
        {
            list.push(scalar(item));
            continue;
        }
        let Some((k, v)) = match_kv(line) else {
            continue;
        };
        key = Some(k.to_string());
        let v = if v.starts_with('#') { "" } else { v };
        let value = if v.is_empty() {
            MetaVal::List(Vec::new())
        } else if v.starts_with('[') && v.ends_with(']') {
            let inner = v[1..v.len() - 1].trim();
            MetaVal::List(if inner.is_empty() {
                Vec::new()
            } else {
                csv_fields(inner).iter().map(|f| scalar(f)).collect()
            })
        } else {
            MetaVal::Scalar(scalar(v))
        };
        if let Some(slot) = meta.iter_mut().find(|(mk, _)| mk == k) {
            slot.1 = value;
        } else {
            meta.push((k.to_string(), value));
        }
    }
    (meta, end)
}

fn squash_ws(s: &str) -> String {
    s.split_whitespace().collect::<Vec<_>>().join(" ")
}

// ---- Wikilinks & Headings ----

pub fn extract_raw_links(text: &str) -> Vec<String> {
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

pub fn normalize_link_target(t: &str) -> String {
    let mut t = t.trim().to_string();
    if let Some(rest) = t.strip_prefix("wiki://") {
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

pub fn extract_links_dedup(text: &str) -> Vec<String> {
    let mut seen = HashSet::new();
    let mut out = Vec::new();
    for raw in extract_raw_links(text) {
        let norm = normalize_link_target(&raw);
        if !norm.is_empty() && seen.insert(norm.clone()) {
            out.push(norm);
        }
    }
    out
}

pub fn extract_headings(body: &str) -> Vec<Heading> {
    let mut out = Vec::new();
    let mut fence = None;
    for (idx, raw) in body.lines().enumerate() {
        if let Some(open) = fence {
            if closes_fence(raw, open) {
                fence = None;
            }
            continue;
        }
        if let Some((open, _)) = code_fence(raw) {
            fence = Some(open);
            continue;
        }
        if let Some((level, text)) = parse_heading(raw) {
            out.push(Heading {
                level,
                text: text.to_string(),
                source_line: idx,
            });
        }
    }
    out
}

pub fn code_fence(line: &str) -> Option<(&str, &str)> {
    let line = line.trim();
    let ch = *line.as_bytes().first()?;
    if !matches!(ch, b'`' | b'~') {
        return None;
    }
    let len = line.bytes().take_while(|&b| b == ch).count();
    (len >= 3).then(|| (&line[..len], line[len..].trim()))
}

pub fn closes_fence(line: &str, open: &str) -> bool {
    code_fence(line).is_some_and(|(marker, lang)| marker.starts_with(open) && lang.is_empty())
}

pub fn parse_heading(line: &str) -> Option<(u8, &str)> {
    let line = line.trim();
    let hashes = line.bytes().take_while(|&b| b == b'#').count();
    if !(1..=6).contains(&hashes) {
        return None;
    }
    let rest = &line[hashes..];
    if !rest.starts_with([' ', '\t']) {
        return None;
    }
    let text = rest.trim().trim_end_matches('#').trim();
    (!text.is_empty()).then_some((hashes as u8, text))
}

// ---- Search & Fuzzy Ranking ----

/// Ranks `page` against lowercase query `q`. Supports multi-term AND queries
/// and fuzzy subsequence fallback on slug/title. Higher score = better match.
pub fn search_score(page: &WikiPage, q: &str) -> Option<i32> {
    if q.is_empty() {
        return Some(0);
    }
    let slug = page.slug.to_lowercase();
    let title = page.title.to_lowercase();
    let summary = page.summary.to_lowercase();
    let tags = page.tags.join(" ");
    let body = page.body.to_lowercase();

    let terms: Vec<&str> = q.split_whitespace().collect();
    if terms.is_empty() {
        return Some(0);
    }

    let mut total = 0i32;
    for term in &terms {
        let mut best = 0i32;
        if slug == *term {
            best = best.max(1000);
        } else if slug.starts_with(term) {
            best = best.max(700);
        } else if slug.contains(term) {
            best = best.max(500);
        }

        if title == *term {
            best = best.max(900);
        } else if title.starts_with(term) {
            best = best.max(650);
        } else if title.contains(term) {
            best = best.max(450);
        }

        if tags.contains(term) {
            best = best.max(350);
        }
        if summary.contains(term) {
            best = best.max(300);
        }
        if best == 0 {
            if let Some(f) = fuzzy_subseq(&slug, term) {
                best = best.max(220 + f);
            } else if let Some(f) = fuzzy_subseq(&title, term) {
                best = best.max(180 + f);
            }
        }
        if best == 0 && body.contains(term) {
            // Bonus for multiple occurrences in body, capped.
            let hits = body.matches(term).take(5).count() as i32;
            best = 60 + hits * 10;
        }

        if best == 0 {
            return None;
        }
        total += best;
    }

    // Bonus for full-phrase match in title or slug.
    if terms.len() > 1 {
        if slug.contains(q) {
            total += 250;
        }
        if title.contains(q) {
            total += 200;
        }
    }

    Some(total)
}

fn fuzzy_subseq(haystack: &str, needle: &str) -> Option<i32> {
    let mut h = haystack.chars().enumerate();
    let mut last_pos: Option<usize> = None;
    let mut bonus = 0i32;
    for nc in needle.chars() {
        let mut found = None;
        for (pos, hc) in h.by_ref() {
            if hc == nc {
                found = Some(pos);
                break;
            }
        }
        let pos = found?;
        if let Some(prev) = last_pos
            && pos == prev + 1
        {
            bonus += 8;
        }
        last_pos = Some(pos);
    }
    Some(bonus.min(80))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn frontmatter_and_fields() {
        let md = "---\ntitle: \"Alpha \\\"Beta\\\"\"\nsummary: One line summary.\nkind: Project\ntags: [rust, 'tui', \"a,b\"]\nscope:\n  - /home/me/project\nupdated: 2026-12-01\n---\n\n# Heading\nSee [[foo]] and [[bar|Bar Label]] and [[wiki://baz#sec]].\n";
        let page = parse_page("alpha".into(), md, false);
        assert_eq!(page.title, "Alpha \"Beta\"");
        assert_eq!(page.summary, "One line summary.");
        assert_eq!(page.kind, "project");
        assert_eq!(page.tags, vec!["rust", "tui", "a,b"]);
        assert_eq!(page.scope, vec!["/home/me/project"]);
        assert_eq!(page.updated, "2026-12-01");
        assert!(!page.is_gated());
        assert_eq!(page.links, vec!["foo", "bar", "baz"]);
        assert_eq!(page.headings.len(), 1);
        assert_eq!(page.headings[0].text, "Heading");
    }

    #[test]
    fn wikilink_extraction_edge_cases() {
        let raw =
            "[[a]] [[b|Label]] [[c#frag]] [[wiki://d.md]] [[a]] [[]] [[bad\nline]] [[unclosed]";
        assert_eq!(extract_links_dedup(raw), vec!["a", "b", "c", "d"]);
    }

    #[test]
    fn backlinks_and_gated_filtering() {
        let p1 = parse_page(
            "hub".into(),
            "---\ntitle: Hub\nkind: project\nupdated: 2026-12-01\n---\nLinks to [[secret]] and [[tool-a]].\n",
            false,
        );
        let p2 = parse_page(
            "tool-a".into(),
            "---\ntitle: Tool A\nkind: tool\nupdated: 2026-11-30\n---\nBack to [[hub]].\n",
            false,
        );
        let p3 = parse_page(
            "secret".into(),
            "---\ntitle: Secret\nkind: topic\ngated: ONLY WHEN ASKED\nupdated: 2026-12-02\n---\nLinks to [[hub]].\n",
            false,
        );
        let mut store = WikiStore {
            pages: vec![p1, p2, p3],
            by_slug: HashMap::new(),
            backlinks: HashMap::new(),
            total_pages: 3,
            total_inbox: 0,
            total_gated: 1,
        };
        store.rebuild_indices();

        // Gated hidden by default
        assert_eq!(store.filter(KindFilter::All, false, "").len(), 2);
        assert_eq!(store.filter(KindFilter::All, true, "").len(), 3);

        // Backlinks to hub: without gated, only tool-a; with gated, secret + tool-a
        assert_eq!(store.visible_backlinks("hub", false), vec!["tool-a"]);
        assert_eq!(
            store.visible_backlinks("hub", true),
            vec!["secret", "tool-a"]
        );

        // Outgoing links from hub hide gated target when !show_gated
        assert_eq!(
            store.visible_links("hub", false),
            vec![("tool-a".to_string(), true)]
        );
        assert_eq!(store.visible_links("hub", true).len(), 2);
    }

    #[test]
    fn search_ranking_prefers_slug_and_title_over_body() {
        let exact = parse_page(
            "deploy".into(),
            "---\ntitle: Deploy CLI\nkind: tool\n---\nRemote runner.\n",
            false,
        );
        let title_hit = parse_page(
            "remote-ops".into(),
            "---\ntitle: Operating with deploy\nkind: topic\n---\nDetails.\n",
            false,
        );
        let body_hit = parse_page(
            "homelab".into(),
            "---\ntitle: Homelab\nkind: project\n---\nUses deploy to talk to boxes.\n",
            false,
        );
        let mut store = WikiStore {
            pages: vec![body_hit, title_hit, exact],
            by_slug: HashMap::new(),
            backlinks: HashMap::new(),
            total_pages: 3,
            total_inbox: 0,
            total_gated: 0,
        };
        store.rebuild_indices();

        let res = store.filter(KindFilter::All, false, "deploy");
        let slugs: Vec<&str> = res.iter().map(|&i| store.pages[i].slug.as_str()).collect();
        assert_eq!(slugs, vec!["deploy", "remote-ops", "homelab"]);
    }

    #[test]
    fn headings_ignore_fenced_code() {
        let body = "# Real\n````md\n~~~\n# Not a heading\n```\n# Also hidden\n````\n## Section\n";
        let hs = extract_headings(body);
        assert_eq!(hs.len(), 2);
        assert_eq!(hs[0].text, "Real");
        assert_eq!(hs[1].text, "Section");
    }
}
