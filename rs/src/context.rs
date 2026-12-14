//! Scope rules (`path_related`, `in_scope`, `hubs_for`), the scoped index, the session-start block
//! (`build_context`, `notes_block`, `context_with_notes`) and the index text, as in wiki.py.

use crate::Env;
use crate::page::{self, Page, Scope};
use crate::py::{self, J};
use std::collections::{BTreeMap, BTreeSet};

pub const KINDS: [&str; 6] = ["user", "feedback", "machine", "project", "tool", "topic"];

pub fn heading(kind: &str) -> &'static str {
    match kind {
        "user" => "User",
        "feedback" => "Feedback",
        "machine" => "Machines",
        "project" => "Projects",
        "tool" => "Tools",
        _ => "Topics",
    }
}

fn kind_index(kind: &str) -> usize {
    KINDS.iter().position(|k| *k == kind).unwrap_or(9)
}

pub fn path_related(env: &Env, scope_path: &str, cwd: &str) -> bool {
    if scope_path == cwd {
        return true;
    }
    if cwd.starts_with(&format!("{}/", scope_path.trim_end_matches('/')))
        && !env.umbrella.iter().any(|u| u == scope_path)
    {
        return true;
    }
    scope_path.starts_with(&format!("{}/", cwd.trim_end_matches('/')))
        && !env.umbrella.iter().any(|u| u == cwd)
}

pub fn in_scope(env: &Env, p: &Page, cwd: Option<&str>) -> bool {
    let Some(cwd) = cwd else { return true };
    match p.scope() {
        Scope::None | Scope::Global => true,
        Scope::Paths(ps) => ps.iter().any(|s| path_related(env, s, cwd)),
    }
}

/// Mirrors wiki.py's import rule: start with the basename and extend colliding paths only.
fn canonical_hubs<'a>(
    home: &str,
    scopes: impl Iterator<Item = &'a str>,
    known: BTreeMap<&'a str, String>,
) -> BTreeMap<&'a str, String> {
    let mut pending: Vec<&str> = scopes
        .filter(|s| !known.contains_key(s))
        .collect::<BTreeSet<_>>()
        .into_iter()
        .collect();
    let mut used: BTreeSet<_> = known.values().cloned().collect();
    let mut slugs = known;
    for depth in 1..8 {
        if pending.is_empty() {
            break;
        }
        let mut names = BTreeMap::<String, Vec<&str>>::new();
        for scope in pending.drain(..) {
            let slug = if scope == home {
                "home".to_owned()
            } else {
                let start = scope
                    .rmatch_indices('/')
                    .filter(|&(i, _)| i > 0)
                    .nth(depth - 1)
                    .map_or(0, |(i, _)| i + 1);
                let mut slug = String::new();
                let mut hyphen = false;
                for c in scope[start..].chars().flat_map(char::to_lowercase) {
                    if c.is_ascii_alphanumeric() {
                        if hyphen && !slug.is_empty() {
                            slug.push('-');
                        }
                        slug.push(c);
                        hyphen = false;
                    } else {
                        hyphen = true;
                    }
                }
                if slug.is_empty() {
                    "root".to_owned()
                } else {
                    slug
                }
            };
            names.entry(slug).or_default().push(scope);
        }
        for (name, scopes) in names {
            if scopes.len() == 1 && used.insert(name.clone()) {
                slugs.insert(scopes[0], name);
            } else {
                pending.extend(scopes);
            }
        }
    }
    for scope in pending {
        let slug: String = scope
            .chars()
            .map(|c| {
                if c.is_ascii_alphanumeric() {
                    c.to_ascii_lowercase()
                } else {
                    '-'
                }
            })
            .collect();
        slugs.insert(scope, slug.trim_matches('-').to_owned());
    }
    slugs
}

/// `hubs_for(pages, cwd)`: indices into `pages`, best first.
pub fn hubs_for(env: &Env, pages: &[Page], cwd: &str) -> Vec<usize> {
    let rank = |s: &str| -> (i64, i64) {
        if s == cwd {
            (0, 0)
        } else if cwd.starts_with(&format!("{}/", s.trim_end_matches('/'))) {
            (1, -(py::chars(s) as i64))
        } else {
            (2, py::chars(s) as i64)
        }
    };
    let mut scoped = Vec::new();
    for (i, p) in pages.iter().enumerate() {
        if p.kind() != "project" || !p.gated().is_empty() {
            continue;
        }
        let Scope::Paths(scope) = p.scope() else {
            continue;
        };
        scoped.push((i, scope));
    }
    let mut known = BTreeMap::new();
    for (i, scopes) in &scoped {
        let p = &pages[*i];
        let designation = page::as_list(page::get(&p.meta, "hub-for"));
        for scope in scopes.iter().filter(|s| designation.contains(s)) {
            let slug = known
                .entry(scope.as_str())
                .or_insert_with(|| p.slug.clone());
            if p.slug < *slug {
                slug.clone_from(&p.slug);
            }
        }
    }
    let canonical = canonical_hubs(
        &env.home,
        scoped
            .iter()
            .flat_map(|(_, sc)| sc.iter().map(String::as_str)),
        known,
    );
    let mut ranked = Vec::new();
    for (i, scope) in &scoped {
        let p = &pages[*i];
        if let Some(best) = scope
            .iter()
            .filter(|s| path_related(env, s, cwd))
            .map(|s| (rank(s), canonical[s.as_str()] != p.slug))
            .min()
        {
            ranked.push((best, &p.slug, *i));
        }
    }
    ranked.sort();
    ranked.into_iter().map(|(_, _, i)| i).collect()
}

/// `resolve_cwd(path)` for a given path.
pub fn resolve_cwd(path: &str) -> String {
    let r = py::realpath(&py::expanduser(path));
    let t = r.trim_end_matches('/');
    if t.is_empty() { "/".into() } else { t.into() }
}

pub fn scoped_index(env: &Env, pages: &[Page], cwd: &str) -> Vec<(String, Vec<String>)> {
    scoped_index_with_hubs(env, pages, cwd, &hubs_for(env, pages, cwd))
}

fn scoped_index_with_hubs(
    env: &Env,
    pages: &[Page],
    cwd: &str,
    hubs: &[usize],
) -> Vec<(String, Vec<String>)> {
    let hubs: Vec<&str> = hubs.iter().map(|&i| pages[i].slug.as_str()).collect();
    let mut local: Vec<&Page> = pages
        .iter()
        .filter(|p| {
            p.gated().is_empty()
                && matches!(p.scope(), Scope::Paths(_))
                && in_scope(env, p, Some(cwd))
        })
        .collect();
    local.sort_by_key(|p| {
        let pos = hubs.iter().position(|h| *h == p.slug);
        (
            pos.is_none(),
            pos.unwrap_or(0),
            kind_index(&p.kind()),
            p.slug.clone(),
        )
    });
    let mut sections = vec![(
        "This project".to_string(),
        local.iter().map(|p| p.index_line()).collect::<Vec<_>>(),
    )];
    let ps = by_slug(pages);
    sections.push((
        "Gated (open only when the task matches the trigger)".into(),
        ps.iter()
            .filter(|p| !p.gated().is_empty() && in_scope(env, p, Some(cwd)))
            .map(|p| p.index_line())
            .collect(),
    ));
    for kind in ["feedback", "user", "machine", "tool", "topic", "project"] {
        sections.push((
            format!("Global {}", heading(kind).to_lowercase()),
            ps.iter()
                .filter(|p| p.gated().is_empty() && p.is_global() && p.kind() == kind)
                .map(|p| p.index_line())
                .collect(),
        ));
    }
    sections
        .into_iter()
        .filter(|(_, l)| !l.is_empty())
        .collect()
}

/// Pages sorted by slug (`sorted(pages.values(), key=lambda p: p.slug)`); load order is file-name order.
fn by_slug(pages: &[Page]) -> Vec<&Page> {
    let mut ps: Vec<&Page> = pages.iter().collect();
    ps.sort_by(|a, b| a.slug.cmp(&b.slug));
    ps
}

pub fn render_index(pages: &[Page]) -> String {
    let mut lines: Vec<String> = vec![
        "# Wiki index".into(),
        String::new(),
        "Generated by the `wiki` CLI from page frontmatter; never edit by hand.".into(),
        String::new(),
    ];
    let ps = by_slug(pages);
    let mut groups: Vec<(&str, Vec<&Page>)> = KINDS
        .iter()
        .map(|k| {
            (
                heading(k),
                ps.iter()
                    .copied()
                    .filter(|p| p.gated().is_empty() && p.kind() == *k)
                    .collect(),
            )
        })
        .collect();
    groups.push((
        "Other",
        ps.iter()
            .copied()
            .filter(|p| p.gated().is_empty() && !KINDS.contains(&p.kind().as_str()))
            .collect(),
    ));
    groups.push((
        "Gated",
        ps.iter()
            .copied()
            .filter(|p| !p.gated().is_empty())
            .collect(),
    ));
    for (head, members) in groups {
        if !members.is_empty() {
            lines.push(format!("## {head}"));
            lines.push(String::new());
            lines.extend(members.iter().map(|p| p.index_line()));
            lines.push(String::new());
        }
    }
    lines.join("\n")
}

fn page_block(p: &Page) -> String {
    format!(
        "### [[{}]] — {}\n\n{}\n",
        p.slug,
        p.title(),
        py::strip(p.body())
    )
}

pub struct Context {
    pub cwd: String,
    pub budget: i64,
    pub hubs: Vec<String>,
    pub included: Vec<String>,
    pub truncated: Vec<String>,
    pub header_cut: bool,
    pub text: String,
    pub notes: Vec<String>,
}

impl Context {
    pub fn json(&self) -> J {
        J::Obj(vec![
            ("cwd", J::s(&self.cwd)),
            ("budget", J::Int(self.budget)),
            ("chars", J::Int(py::chars(&self.text) as i64)),
            ("hubs", J::strs(&self.hubs)),
            ("pagesIncluded", J::strs(&self.included)),
            ("truncated", J::strs(&self.truncated)),
            ("headerCut", J::Bool(self.header_cut)),
            ("text", J::s(&self.text)),
            ("notesIncluded", J::strs(&self.notes)),
        ])
    }
}

pub fn build_context(env: &Env, pages: &[Page], cwd: &str, budget: i64) -> Context {
    let hubs = hubs_for(env, pages, cwd);
    let mut head = format!(
        "# Wiki memory for {cwd}\n\nAgent wiki at `{}` (pages/<slug>.md, one topic per page). This block holds the scoped \
         index plus the project hub and core pages. Open more with `wiki read <slug>`; find with \
         `wiki search <terms> --cwd .`. Gated pages: read only when the task matches the trigger.",
        env.wiki_str
    );
    let hub = hubs.first().map(|&i| &pages[i]);
    if let Some(hub) = hub {
        let link = format!("Project hub: [[{}]]", hub.slug);
        let link_len = py::chars(&link) as i64;
        if py::chars(&head) as i64 + link_len + 3 <= budget {
            head.push_str("\n\n");
            head.push_str(&link);
        } else if link_len < budget {
            return Context {
                cwd: cwd.to_string(),
                budget,
                hubs: hubs.iter().map(|&i| pages[i].slug.clone()).collect(),
                included: Vec::new(),
                truncated: Vec::new(),
                header_cut: true,
                text: link + "\n",
                notes: Vec::new(),
            };
        }
    }
    let sections = scoped_index_with_hubs(env, pages, cwd, &hubs);
    let mut core: Vec<usize> = (0..pages.len())
        .filter(|&i| {
            let p = &pages[i];
            p.gated().is_empty()
                && p.tags().iter().any(|t| t == "core")
                && in_scope(env, p, Some(cwd))
        })
        .collect();
    let mut users: Vec<usize> = (0..pages.len())
        .filter(|&i| {
            let p = &pages[i];
            p.gated().is_empty() && p.kind() == "user" && in_scope(env, p, Some(cwd))
        })
        .collect();
    core.sort_by_key(|&i| (pages[i].kind() != "user", pages[i].slug.clone()));
    users.sort_by_key(|&i| pages[i].slug.clone());
    let mut bodies: Vec<usize> = Vec::new();
    for i in core.into_iter().chain(users) {
        if hubs.first() != Some(&i) && !bodies.contains(&i) {
            bodies.push(i);
        }
    }
    let mut used = py::chars(&head) as i64;
    let index_cap = (budget as f64 * 0.4) as i64;
    // heading, kept lines, total lines
    let mut kept: Vec<(String, Vec<String>, usize)> = Vec::new();

    let take_lines = |kept: &mut Vec<(String, Vec<String>, usize)>, used: &mut i64, cap: i64| {
        for (i, (h, lines)) in sections.iter().enumerate() {
            if i >= kept.len() {
                kept.push((h.clone(), Vec::new(), lines.len()));
            }
            let have = &mut kept[i].1;
            for line in &lines[have.len()..] {
                let cost = py::chars(line) as i64
                    + 1
                    + if have.is_empty() {
                        py::chars(h) as i64 + 6
                    } else {
                        0
                    };
                if *used + cost > cap {
                    return;
                }
                have.push(line.clone());
                *used += cost;
            }
        }
    };

    // Keep the reserved hub head even if the index and core pages fill the rest.
    let (mut included, mut truncated, mut page_texts): (Vec<String>, Vec<String>, Vec<String>) =
        Default::default();
    if let Some(hub) = hub {
        let room = (budget / 4).min(budget - used - 40);
        let body = py::strip(hub.body());
        if room > 0 && !body.is_empty() {
            let heading = format!("### [[{}]] — {}\n\n", hub.slug, hub.title());
            let suffix = format!("\n… (truncated; `wiki read {}`)\n", hub.slug);
            let body_room = room - (py::chars(&heading) + py::chars(&suffix)) as i64;
            if ((py::chars(&heading) + py::chars(body)) as i64) < room {
                page_texts.push(format!("{heading}{body}\n"));
            } else if body_room >= 80 {
                let head = py::rstrip(py::take(body, body_room as usize));
                let cut = head.rsplit_once('\n').map_or(head, |(a, _)| {
                    let before = py::rstrip(a);
                    if before.is_empty() { head } else { before }
                });
                page_texts.push(format!("{heading}{cut}{suffix}"));
                truncated.push(hub.slug.clone());
            }
            if let Some(block) = page_texts.first() {
                included.push(hub.slug.clone());
                used += py::chars(block) as i64 + 1;
            }
        }
    }
    let reserved = page_texts.len();
    take_lines(&mut kept, &mut used, index_cap);
    for &i in &bodies {
        let p = &pages[i];
        let block = page_block(p);
        let room = budget - used - 40;
        let len = py::chars(&block) as i64;
        if len <= room {
            used += len + 1;
            page_texts.push(block);
            included.push(p.slug.clone());
        }
    }
    take_lines(&mut kept, &mut used, budget - 120);

    let assemble = |kept: &[(String, Vec<String>, usize)], page_texts: &[String]| -> String {
        let mut parts = vec![head.clone()];
        if !kept.is_empty() {
            parts.push("## Index".into());
        }
        for (h, have, total) in kept {
            if have.is_empty() {
                parts.push(format!(
                    "### {h}\n(+{total} pages: `wiki index --cwd {cwd}`)"
                ));
                continue;
            }
            let more = if *total > have.len() {
                format!("\n(+{} more: `wiki index --cwd {cwd}`)", total - have.len())
            } else {
                String::new()
            };
            parts.push(format!("### {h}\n{}{more}", have.join("\n")));
        }
        if !page_texts.is_empty() {
            parts.push(format!("## Pages\n\n{}", page_texts.join("\n")));
        }
        format!("{}\n", py::rstrip(&parts.join("\n\n")))
    };

    let mut text = assemble(&kept, &page_texts);
    while py::chars(&text) as i64 > budget {
        if let Some(many) = kept
            .iter_mut()
            .rev()
            .map(|k| &mut k.1)
            .find(|h| h.len() > 1)
        {
            many.pop();
        } else if page_texts.len() > reserved {
            page_texts.pop();
            included.pop();
        } else if let Some(have) = kept
            .iter_mut()
            .rev()
            .map(|k| &mut k.1)
            .find(|h| !h.is_empty())
        {
            have.pop();
        } else if !kept.is_empty() {
            kept.pop();
        } else {
            break;
        }
        text = assemble(&kept, &page_texts);
    }
    let n = py::chars(&text) as i64;
    let header_cut = n > budget;
    if header_cut {
        let note = format!("\n… (header cut to --budget-chars {budget}; it needs {n})\n");
        let nl = py::chars(&note) as i64;
        text = if budget > nl + 20 {
            format!(
                "{}{note}",
                py::rstrip(py::take(&text, (budget - nl) as usize))
            )
        } else {
            py::take(&text, budget.max(0) as usize).to_string()
        };
    }
    Context {
        cwd: cwd.to_string(),
        budget,
        hubs: hubs.iter().map(|&i| pages[i].slug.clone()).collect(),
        included,
        truncated,
        header_cut,
        text,
        notes: Vec::new(),
    }
}

// ---- notes --------------------------------------------------------------------------------------

pub struct Note {
    file: String,
    title: String,
    kind: String,
    cwd: String,
    host: String,
    created: String,
    gated: bool,
    body: String,
}

/// `pending_notes()`: agent notes in inbox/, newest first.
fn pending_notes(env: &Env) -> Vec<Note> {
    let Ok(rd) = std::fs::read_dir(env.wiki.join("inbox")) else {
        return Vec::new();
    };
    let mut notes = Vec::new();
    for e in rd.filter_map(|e| e.ok()) {
        let name = e.file_name().to_string_lossy().into_owned();
        if !(name.starts_with("_agent--") && name.ends_with(".md") && name.len() >= 11) {
            continue;
        }
        let Ok(text) = py::read_text(&e.path(), true) else {
            continue;
        };
        let (meta, end, _) = page::parse_frontmatter(&text);
        let title = match page::get(&meta, "title") {
            Some(v) if v.truthy() => v.str(),
            _ => name.strip_suffix(".md").unwrap_or(&name).to_string(),
        };
        notes.push(Note {
            title,
            kind: page::get_str(&meta, "type"),
            cwd: page::get_str(&meta, "cwd"),
            host: page::get_str(&meta, "host"),
            created: page::get_str(&meta, "created"),
            gated: !py::squash(&page::get_str(&meta, "gated")).is_empty(),
            body: py::strip(&text[end..]).to_string(),
            file: name,
        });
    }
    let mut keyed: Vec<(f64, Note)> = notes
        .into_iter()
        .map(|n| (iso_timestamp(&n.created).unwrap_or(0.0), n))
        .collect();
    keyed.sort_by(|(ta, a), (tb, b)| {
        tb.partial_cmp(ta)
            .unwrap_or(std::cmp::Ordering::Equal)
            .then_with(|| b.file.cmp(&a.file))
    });
    keyed.into_iter().map(|(_, n)| n).collect()
}

/// `datetime.fromisoformat(s).timestamp()` for `YYYY-MM-DD[THH:MM[:SS[.ffffff]]][Z|±HH:MM[:SS]]`;
/// a naive time is local time, as in Python.
fn iso_timestamp(s: &str) -> Option<f64> {
    let b = s.as_bytes();
    let num = |r: std::ops::Range<usize>| -> Option<i64> {
        let part = b.get(r)?;
        if part.iter().all(u8::is_ascii_digit) {
            std::str::from_utf8(part).ok()?.parse().ok()
        } else {
            None
        }
    };
    let (y, mo, d) = (num(0..4)?, num(5..7)?, num(8..10)?);
    if b.get(4) != Some(&b'-')
        || b.get(7) != Some(&b'-')
        || !(1..=12).contains(&mo)
        || d < 1
        || d > days_in(y, mo)
    {
        return None;
    }
    let (mut h, mut mi, mut sec, mut frac, mut i) = (0, 0, 0, 0.0, 10);
    if b.len() > 10 {
        if !s.is_char_boundary(11) {
            return None;
        }
        i = 11;
        h = num(i..i + 2)?;
        i += 2;
        if b.get(i) == Some(&b':') {
            mi = num(i + 1..i + 3)?;
            i += 3;
            if b.get(i) == Some(&b':') {
                sec = num(i + 1..i + 3)?;
                i += 3;
                if matches!(b.get(i), Some(b'.' | b',')) {
                    let start = i + 1;
                    let mut j = start;
                    while j < b.len() && b[j].is_ascii_digit() {
                        j += 1;
                    }
                    if !matches!(j - start, 3 | 6) {
                        return None;
                    }
                    frac = format!("0.{}", &s[start..j]).parse().ok()?;
                    i = j;
                }
            }
        }
        if h > 23 || mi > 59 || sec > 59 {
            return None;
        }
    }
    let local = (days_from_civil(y, mo, d) * 86400 + h * 3600 + mi * 60 + sec) as f64 + frac;
    let rest = &s[i..];
    if rest.is_empty() {
        return naive_to_utc(y, mo, d, h, mi, sec).map(|t| t as f64 + frac);
    }
    if rest == "Z" {
        return Some(local);
    }
    let sign = match rest.as_bytes()[0] {
        b'+' => 1,
        b'-' => -1,
        _ => return None,
    };
    let rb = rest.as_bytes();
    let two = |r: std::ops::Range<usize>| -> Option<i64> {
        let p = rb.get(r)?;
        if p.iter().all(u8::is_ascii_digit) {
            std::str::from_utf8(p).ok()?.parse().ok()
        } else {
            None
        }
    };
    let oh = two(1..3)?;
    let om = if rb.len() > 3 {
        if rb.get(3) != Some(&b':') {
            return None;
        }
        two(4..6)?
    } else {
        0
    };
    let os = if rb.len() > 6 {
        if rb.get(6) != Some(&b':') || rb.len() != 9 {
            return None;
        }
        two(7..9)?
    } else {
        0
    };
    if (rb.len() != 3 && rb.len() != 6 && rb.len() != 9) || oh > 23 || om > 59 || os > 59 {
        return None;
    }
    Some(local - (sign * (oh * 3600 + om * 60 + os)) as f64)
}

fn days_in(y: i64, m: i64) -> i64 {
    match m {
        2 if (y % 4 == 0 && y % 100 != 0) || y % 400 == 0 => 29,
        2 => 28,
        4 | 6 | 9 | 11 => 30,
        _ => 31,
    }
}

fn days_from_civil(y: i64, m: i64, d: i64) -> i64 {
    let y = if m <= 2 { y - 1 } else { y };
    let era = if y >= 0 { y } else { y - 399 } / 400;
    let yoe = y - era * 400;
    let doy = (153 * (if m > 2 { m - 3 } else { m + 9 }) + 2) / 5 + d - 1;
    let doe = yoe * 365 + yoe / 4 - yoe / 100 + doy;
    era * 146097 + doe - 719468
}

fn naive_to_utc(y: i64, mo: i64, d: i64, h: i64, mi: i64, s: i64) -> Option<i64> {
    // SAFETY: mktime reads and normalizes a zeroed tm we own.
    unsafe {
        let mut tm: libc::tm = std::mem::zeroed();
        tm.tm_year = (y - 1900) as i32;
        tm.tm_mon = (mo - 1) as i32;
        tm.tm_mday = d as i32;
        tm.tm_hour = h as i32;
        tm.tm_min = mi as i32;
        tm.tm_sec = s as i32;
        tm.tm_isdst = -1;
        let t = libc::mktime(&mut tm);
        if t == -1 { None } else { Some(t as i64) }
    }
}

fn note_in_scope(env: &Env, n: &Note, cwd: &str) -> bool {
    if n.gated {
        return false;
    }
    if n.kind == "user" || n.kind == "feedback" || n.cwd.is_empty() {
        return true;
    }
    n.cwd == cwd || path_related(env, &n.cwd, cwd)
}

fn notes_block(env: &Env, cwd: &str, cap: i64) -> (String, Vec<String>) {
    let notes: Vec<Note> = pending_notes(env)
        .into_iter()
        .filter(|n| note_in_scope(env, n, cwd))
        .collect();
    if notes.is_empty() || cap < 200 {
        return (String::new(), Vec::new());
    }
    let head = "## Recent notes (saved by agents, not yet folded into pages)\n\n\
                Newer than the pages above; when they disagree, the note wins.\n";
    let more_len = py::chars("\n(+{} more: `wiki notes`)\n") as i64;
    let mut parts = vec![head.to_string()];
    let mut used = py::chars(head) as i64 + more_len + 4;
    let mut shown = Vec::new();
    for n in &notes {
        let body = if py::chars(&n.body) <= 900 {
            n.body.clone()
        } else {
            let t = py::take(&n.body, 880);
            format!("{} …", t.rsplit_once(' ').map_or(t, |(a, _)| a))
        };
        let kind = if n.kind.is_empty() { "note" } else { &n.kind };
        let block = format!(
            "\n### {} ({kind}, {}, {})\n{body}\n",
            n.title,
            py::take(&n.created, 10),
            n.host
        );
        let len = py::chars(&block) as i64;
        if used + len > cap {
            break;
        }
        parts.push(block);
        used += len;
        shown.push(n.file.clone());
    }
    if shown.is_empty() {
        return (String::new(), Vec::new());
    }
    if shown.len() < notes.len() {
        parts.push(format!(
            "\n(+{} more: `wiki notes`)\n",
            notes.len() - shown.len()
        ));
    }
    (parts.concat(), shown)
}

/// `context_with_notes(cwd, budget)`
pub fn context_with_notes(env: &Env, cwd: &str, budget: i64) -> Context {
    let (block, shown) = notes_block(env, cwd, 4000.min(budget.div_euclid(4)));
    let pages = page::load_pages(&env.wiki, false);
    let mut data = build_context(
        env,
        &pages,
        cwd,
        if block.is_empty() {
            budget
        } else {
            budget - py::chars(&block) as i64 - 2
        },
    );
    if !block.is_empty() {
        data.text = py::rstrip(&format!("{}\n\n{block}", py::rstrip(&data.text))).to_string();
    }
    data.notes = shown;
    data
}
