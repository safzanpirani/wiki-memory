//! Wikipedia-style Markdown renderer for wiki-tui.
//!
//! Renders an article header plus Markdown body (H1-H3 hierarchy, wrapped prose,
//! bullet/numbered lists, fenced code blocks with border and tint, inline code,
//! tables, blockquotes, bold/italic, and distinct `[[wikilinks]]`) into owned
//! Ratatui `Line<'static>` values, along with a heading-to-line map and
//! clickable wikilink coordinates.

use crate::theme::Palette;
use crate::wiki::{
    WikiPage, WikiStore, closes_fence, code_fence, normalize_link_target, parse_heading,
};
use ratatui::style::{Modifier, Style};
use ratatui::text::{Line, Span};
use unicode_width::{UnicodeWidthChar, UnicodeWidthStr};

#[derive(Clone, Debug)]
pub struct LinkHit {
    pub line: usize,
    pub col_start: u16,
    pub col_end: u16,
    pub target: String,
}

#[derive(Clone, Debug, Default)]
pub struct RenderedArticle {
    pub lines: Vec<Line<'static>>,
    /// Rendered line index for each heading in `page.headings`.
    pub heading_lines: Vec<usize>,
    /// Clickable `[[wikilink]]` coordinates in rendered line space.
    pub link_hits: Vec<LinkHit>,
}

pub fn render_article(
    page: &WikiPage,
    store: &WikiStore,
    show_gated: bool,
    width: u16,
    p: &Palette,
) -> RenderedArticle {
    let w = (width as usize).max(20);
    let mut out = RenderedArticle::default();

    // ---- Wikipedia-style article header ----
    render_header(page, store, show_gated, w, p, &mut out);

    // ---- Markdown body ----
    let raw_lines: Vec<&str> = page.body.lines().collect();
    let mut i = 0usize;
    let mut heading_cursor = 0usize;

    while i < raw_lines.len() {
        let raw = raw_lines[i];
        let trimmed = raw.trim();

        // Blank line
        if trimmed.is_empty() {
            if !out.lines.is_empty() && !is_blank_line(out.lines.last()) {
                out.lines.push(Line::default());
            }
            i += 1;
            continue;
        }

        // Fenced code block
        if let Some((fence, lang)) = code_fence(trimmed) {
            let code_bg = p.code_bg();
            let top_label = if lang.is_empty() {
                "┌─ code ".to_string()
            } else {
                format!("┌─ {lang} ")
            };
            let fill = w.saturating_sub(top_label.width() + 1);
            out.lines.push(Line::from(vec![Span::styled(
                format!("{top_label}{}", "─".repeat(fill)),
                Style::new().fg(p.border.c()).bg(p.background.c()),
            )]));

            i += 1;
            while i < raw_lines.len() {
                let cl = raw_lines[i];
                if closes_fence(cl, fence) {
                    i += 1;
                    break;
                }
                for seg in wrap_plain(cl, w.saturating_sub(3).max(8)) {
                    let pad = w.saturating_sub(seg.width() + 2);
                    out.lines.push(Line::from(vec![
                        Span::styled("│ ", Style::new().fg(p.border.c()).bg(code_bg.c())),
                        Span::styled(
                            format!("{seg}{}", " ".repeat(pad)),
                            Style::new().fg(p.text.c()).bg(code_bg.c()),
                        ),
                    ]));
                }
                i += 1;
            }
            let bot = format!("└{}", "─".repeat(w.saturating_sub(2)));
            out.lines.push(Line::from(Span::styled(
                bot,
                Style::new().fg(p.border.c()).bg(p.background.c()),
            )));
            continue;
        }

        // Horizontal rule
        if is_hr(trimmed) {
            out.lines.push(Line::from(Span::styled(
                "─".repeat(w.saturating_sub(1)),
                p.border.fg(),
            )));
            i += 1;
            continue;
        }

        // Heading
        if let Some((level, htext)) = parse_heading(trimmed) {
            if !out.lines.is_empty() && !is_blank_line(out.lines.last()) {
                out.lines.push(Line::default());
            }
            let line_idx = out.lines.len();
            if heading_cursor < page.headings.len() {
                out.heading_lines.push(line_idx);
                heading_cursor += 1;
            }
            let (style, prefix) = match level {
                1 => (
                    Style::new()
                        .fg(p.heading_1().c())
                        .add_modifier(Modifier::BOLD),
                    "",
                ),
                2 => (
                    Style::new()
                        .fg(p.heading_2().c())
                        .add_modifier(Modifier::BOLD),
                    "§ ",
                ),
                _ => (
                    Style::new()
                        .fg(p.heading_3().c())
                        .add_modifier(Modifier::BOLD),
                    "▸ ",
                ),
            };
            let mut spans = Vec::new();
            if !prefix.is_empty() {
                spans.push(Span::styled(prefix.to_string(), p.accent.fg()));
            }
            let inline = parse_inline(htext, style, store, show_gated, p);
            let wrapped = wrap_styled(inline, w.saturating_sub(prefix.width()), prefix.width());
            for (wi, (wspans, hits)) in wrapped.into_iter().enumerate() {
                let mut line_spans = Vec::new();
                let x_off = if wi == 0 {
                    if !prefix.is_empty() {
                        line_spans.push(Span::styled(prefix.to_string(), p.accent.fg()));
                    }
                    prefix.width()
                } else {
                    if !prefix.is_empty() {
                        line_spans.push(Span::raw(" ".repeat(prefix.width())));
                    }
                    prefix.width()
                };
                let cur_line = out.lines.len();
                for (cs, ce, target) in hits {
                    out.link_hits.push(LinkHit {
                        line: cur_line,
                        col_start: (cs + x_off) as u16,
                        col_end: (ce + x_off) as u16,
                        target,
                    });
                }
                line_spans.extend(wspans);
                out.lines.push(Line::from(line_spans));
            }
            if level <= 2 {
                let rule_ch = if level == 1 { "═" } else { "─" };
                let rule_w = w
                    .min(htext.width() + prefix.width() + 12)
                    .min(w.saturating_sub(1));
                out.lines.push(Line::from(Span::styled(
                    rule_ch.repeat(rule_w),
                    p.border.fg(),
                )));
            }
            i += 1;
            continue;
        }

        // Markdown table
        if trimmed.starts_with('|')
            && i + 1 < raw_lines.len()
            && is_table_sep(raw_lines[i + 1].trim())
        {
            let mut rows: Vec<Vec<String>> = Vec::new();
            rows.push(split_table_row(trimmed));
            i += 2; // skip header + separator
            while i < raw_lines.len() {
                let r = raw_lines[i].trim();
                if !r.starts_with('|') {
                    break;
                }
                rows.push(split_table_row(r));
                i += 1;
            }
            render_table(&rows, w, store, show_gated, p, &mut out);
            continue;
        }

        // Blockquote
        if trimmed.starts_with('>') {
            let mut quote_text = Vec::new();
            while i < raw_lines.len() && raw_lines[i].trim_start().starts_with('>') {
                let content = raw_lines[i]
                    .trim_start()
                    .trim_start_matches('>')
                    .trim_start();
                quote_text.push(content);
                i += 1;
            }
            let joined = quote_text.join(" ");
            let base = Style::new()
                .fg(p.dim.mix(p.text, 0.45).c())
                .add_modifier(Modifier::ITALIC);
            let tokens = parse_inline(&joined, base, store, show_gated, p);
            for (wspans, hits) in wrap_styled(tokens, w.saturating_sub(3), 0) {
                let cur_line = out.lines.len();
                for (cs, ce, target) in hits {
                    out.link_hits.push(LinkHit {
                        line: cur_line,
                        col_start: (cs + 2) as u16,
                        col_end: (ce + 2) as u16,
                        target,
                    });
                }
                let mut ls = vec![Span::styled("▎ ".to_string(), p.accent.fg())];
                ls.extend(wspans);
                out.lines.push(Line::from(ls));
            }
            continue;
        }

        // Bullet or numbered list item
        if let Some((indent, marker, rest)) = parse_list_item(raw) {
            let pad_left = (indent / 2).min(4) * 2;
            let prefix = format!("{}{} ", " ".repeat(pad_left), marker);
            let cont = " ".repeat(prefix.width());
            let base = p.text.fg();
            let tokens = parse_inline(rest, base, store, show_gated, p);
            let avail = w.saturating_sub(prefix.width()).max(12);
            for (wi, (wspans, hits)) in wrap_styled(tokens, avail, 0).into_iter().enumerate() {
                let cur_line = out.lines.len();
                let x_off = prefix.width();
                for (cs, ce, target) in hits {
                    out.link_hits.push(LinkHit {
                        line: cur_line,
                        col_start: (cs + x_off) as u16,
                        col_end: (ce + x_off) as u16,
                        target,
                    });
                }
                let mut ls = if wi == 0 {
                    vec![
                        Span::raw(" ".repeat(pad_left)),
                        Span::styled(format!("{marker} "), p.accent.fg()),
                    ]
                } else {
                    vec![Span::raw(cont.clone())]
                };
                ls.extend(wspans);
                out.lines.push(Line::from(ls));
            }
            i += 1;
            continue;
        }

        // Regular paragraph (merge consecutive plain lines)
        let mut para = Vec::new();
        while i < raw_lines.len() {
            let l = raw_lines[i];
            let lt = l.trim();
            if lt.is_empty()
                || lt.starts_with("```")
                || lt.starts_with("~~~")
                || lt.starts_with('>')
                || is_hr(lt)
                || parse_heading(lt).is_some()
                || parse_list_item(l).is_some()
                || (lt.starts_with('|')
                    && i + 1 < raw_lines.len()
                    && is_table_sep(raw_lines[i + 1].trim()))
            {
                break;
            }
            para.push(lt);
            i += 1;
        }
        let joined = para.join(" ");
        let tokens = parse_inline(&joined, p.text.fg(), store, show_gated, p);
        for (wspans, hits) in wrap_styled(tokens, w.saturating_sub(1), 0) {
            let cur_line = out.lines.len();
            for (cs, ce, target) in hits {
                out.link_hits.push(LinkHit {
                    line: cur_line,
                    col_start: cs as u16,
                    col_end: ce as u16,
                    target,
                });
            }
            out.lines.push(Line::from(wspans));
        }
    }

    // Pad heading_lines if any edge-case mismatch occurred
    while out.heading_lines.len() < page.headings.len() {
        out.heading_lines.push(0);
    }

    out
}

fn render_header(
    page: &WikiPage,
    store: &WikiStore,
    show_gated: bool,
    w: usize,
    p: &Palette,
    out: &mut RenderedArticle,
) {
    let hbg = p.header_bg();
    let kind_col = p.kind_color(&page.kind);

    // Title wrapped on header_bg
    let title_style = Style::new()
        .fg(p.heading_1().c())
        .bg(hbg.c())
        .add_modifier(Modifier::BOLD);
    for seg in wrap_plain(&page.title, w.saturating_sub(2)) {
        let pad = w.saturating_sub(seg.width() + 1);
        out.lines.push(Line::from(vec![
            Span::styled(" ", Style::new().bg(hbg.c()).fg(p.text.c())),
            Span::styled(format!("{seg}{}", " ".repeat(pad)), title_style),
        ]));
    }

    // Metadata strip: kind badge · slug · updated · links · backlinks
    let link_cnt = store.visible_links(&page.slug, show_gated).len();
    let back_cnt = store.visible_backlinks(&page.slug, show_gated).len();
    let kind_label = if page.is_inbox && !page.note_type.is_empty() {
        format!(" INBOX:{} ", page.note_type.to_uppercase())
    } else {
        format!(" {} ", page.kind.to_uppercase())
    };
    let mut meta_spans: Vec<Span<'static>> = vec![
        Span::styled(" ", Style::new().bg(hbg.c()).fg(p.text.c())),
        Span::styled(
            kind_label,
            Style::new()
                .bg(kind_col.c())
                .fg(p.background.c())
                .add_modifier(Modifier::BOLD),
        ),
        Span::styled(
            format!("  [[{}]]", page.slug),
            Style::new().bg(hbg.c()).fg(p.dim.c()),
        ),
    ];
    if !page.updated.is_empty() {
        meta_spans.push(Span::styled(
            format!("  ·  updated {}", page.updated),
            Style::new().bg(hbg.c()).fg(p.dim.c()),
        ));
    }
    meta_spans.push(Span::styled(
        format!("  ·  {link_cnt} links · {back_cnt} backlinks"),
        Style::new().bg(hbg.c()).fg(p.dim.c()),
    ));
    if !page.sources.is_empty() {
        meta_spans.push(Span::styled(
            format!(" · {} sources", page.sources.len()),
            Style::new().bg(hbg.c()).fg(p.dim.c()),
        ));
    }
    if !page.host.is_empty() {
        meta_spans.push(Span::styled(
            format!("  ·  {}", page.host),
            Style::new().bg(hbg.c()).fg(p.dim.c()),
        ));
    }
    let meta_w: usize = meta_spans.iter().map(|s| s.content.width()).sum();
    if meta_w < w {
        meta_spans.push(Span::styled(
            " ".repeat(w - meta_w),
            Style::new().bg(hbg.c()).fg(p.dim.c()),
        ));
    }
    out.lines.push(Line::from(meta_spans));

    // Tags / scope row (if present)
    if !page.tags.is_empty() || !page.scope.is_empty() {
        let mut row: Vec<Span<'static>> =
            vec![Span::styled(" ", Style::new().bg(hbg.c()).fg(p.dim.c()))];
        for tag in &page.tags {
            row.push(Span::styled(
                format!("#{tag} "),
                Style::new().bg(hbg.c()).fg(p.accent.mix(p.dim, 0.3).c()),
            ));
        }
        if !page.scope.is_empty() {
            let scope_txt = page.scope.join(", ");
            row.push(Span::styled(
                format!("scope: {scope_txt}"),
                Style::new().bg(hbg.c()).fg(p.dim.c()),
            ));
        }
        let rw: usize = row.iter().map(|s| s.content.width()).sum();
        if rw < w {
            row.push(Span::styled(
                " ".repeat(w - rw),
                Style::new().bg(hbg.c()).fg(p.dim.c()),
            ));
        }
        out.lines.push(Line::from(row));
    }

    // Summary
    if !page.summary.is_empty() {
        let sum_style = Style::new()
            .fg(p.text.mix(p.dim, 0.3).c())
            .bg(hbg.c())
            .add_modifier(Modifier::ITALIC);
        for seg in wrap_plain(&page.summary, w.saturating_sub(2)) {
            let pad = w.saturating_sub(seg.width() + 1);
            out.lines.push(Line::from(vec![
                Span::styled(" ", Style::new().bg(hbg.c()).fg(p.dim.c())),
                Span::styled(format!("{seg}{}", " ".repeat(pad)), sum_style),
            ]));
        }
    }

    // Gated banner
    if let Some(trigger) = &page.gated {
        let warn_bg = p.danger.mix(p.background, 0.78);
        let msg = format!(" GATED · Trigger: {trigger}");
        for seg in wrap_plain(&msg, w.saturating_sub(1)) {
            let pad = w.saturating_sub(seg.width());
            out.lines.push(Line::from(Span::styled(
                format!("{seg}{}", " ".repeat(pad)),
                Style::new()
                    .fg(p.danger.c())
                    .bg(warn_bg.c())
                    .add_modifier(Modifier::BOLD),
            )));
        }
    }

    // Divider below header
    out.lines.push(Line::from(Span::styled(
        "━".repeat(w.saturating_sub(1)),
        p.border.fg(),
    )));
    out.lines.push(Line::default());
}

fn render_table(
    rows: &[Vec<String>],
    w: usize,
    store: &WikiStore,
    show_gated: bool,
    p: &Palette,
    out: &mut RenderedArticle,
) {
    let cols = rows.iter().map(|r| r.len()).max().unwrap_or(0);
    if cols == 0 {
        return;
    }
    let mut widths = vec![3usize; cols];
    for r in rows {
        for (c, cell) in r.iter().enumerate() {
            widths[c] = widths[c].max(cell.width());
        }
    }
    // Shrink widest columns if table exceeds pane width
    let overhead = cols * 3 + 1;
    let budget = w.saturating_sub(overhead).max(cols * 3);
    while widths.iter().sum::<usize>() > budget {
        if let Some((idx, _)) = widths.iter().enumerate().max_by_key(|&(_, &v)| v) {
            if widths[idx] <= 4 {
                break;
            }
            widths[idx] -= 1;
        } else {
            break;
        }
    }

    let border_line = |left: &str, mid: &str, right: &str| -> Line<'static> {
        let mut s = String::from(left);
        for (idx, &cw) in widths.iter().enumerate() {
            s.push_str(&"─".repeat(cw + 2));
            s.push_str(if idx + 1 == cols { right } else { mid });
        }
        Line::from(Span::styled(s, p.border.fg()))
    };

    out.lines.push(border_line("┌", "┬", "┐"));
    for (ri, r) in rows.iter().enumerate() {
        let mut spans: Vec<Span<'static>> = vec![Span::styled("│".to_string(), p.border.fg())];
        let base = if ri == 0 {
            Style::new()
                .fg(p.heading_2().c())
                .add_modifier(Modifier::BOLD)
        } else {
            p.text.fg()
        };
        for (c, &cw) in widths.iter().enumerate() {
            let cell = r.get(c).map(|s| s.as_str()).unwrap_or("");
            let truncated = truncate_width(cell, cw);
            let pad = cw.saturating_sub(truncated.width());
            spans.push(Span::raw(" "));
            let cell_tokens = parse_inline(&truncated, base, store, show_gated, p);
            for tok in cell_tokens {
                spans.push(Span::styled(tok.text, tok.style));
            }
            if pad > 0 {
                spans.push(Span::raw(" ".repeat(pad)));
            }
            spans.push(Span::raw(" "));
            spans.push(Span::styled("│".to_string(), p.border.fg()));
        }
        out.lines.push(Line::from(spans));
        if ri == 0 && rows.len() > 1 {
            out.lines.push(border_line("├", "┼", "┤"));
        }
    }
    out.lines.push(border_line("└", "┴", "┘"));
}

// ---- Inline parser & styled wrapper ----

#[derive(Clone)]
struct InlineTok {
    text: String,
    style: Style,
    link: Option<String>,
}

fn parse_inline(
    s: &str,
    base: Style,
    store: &WikiStore,
    show_gated: bool,
    p: &Palette,
) -> Vec<InlineTok> {
    let mut out = Vec::new();
    let bytes = s.as_bytes();
    let mut i = 0usize;
    let mut buf = String::new();

    let flush = |buf: &mut String, out: &mut Vec<InlineTok>| {
        if !buf.is_empty() {
            out.push(InlineTok {
                text: std::mem::take(buf),
                style: base,
                link: None,
            });
        }
    };

    while i < bytes.len() {
        // [[wikilink]]
        if bytes[i..].starts_with(b"[[")
            && let Some(end_rel) = s[i + 2..].find("]]")
        {
            let inner = &s[i + 2..i + 2 + end_rel];
            if !inner.is_empty() && !inner.contains('\n') {
                flush(&mut buf, &mut out);
                let (raw_target, display) = if let Some((t, lbl)) = inner.split_once('|') {
                    (t, lbl.to_string())
                } else {
                    (inner, format!("[[{inner}]]"))
                };
                let target = normalize_link_target(raw_target.split('#').next().unwrap_or(""));
                let exists = match store.get(&target) {
                    Some(pg) => show_gated || !pg.is_gated(),
                    None => false,
                };
                let style = if exists {
                    Style::new()
                        .fg(p.wikilink().c())
                        .add_modifier(Modifier::UNDERLINED)
                } else {
                    Style::new()
                        .fg(p.broken_link().c())
                        .add_modifier(Modifier::DIM)
                };
                out.push(InlineTok {
                    text: display,
                    style,
                    link: Some(target),
                });
                i += 2 + end_rel + 2;
                continue;
            }
        }

        // Inline code `...`
        if bytes[i] == b'`'
            && let Some(end_rel) = s[i + 1..].find('`')
        {
            let code = &s[i + 1..i + 1 + end_rel];
            if !code.is_empty() {
                flush(&mut buf, &mut out);
                out.push(InlineTok {
                    text: format!(" {code} "),
                    style: Style::new()
                        .fg(p.accent.mix(p.text, 0.4).c())
                        .bg(p.inline_code_bg().c()),
                    link: None,
                });
                i += 1 + end_rel + 1;
                continue;
            }
        }

        // Bold **...**
        if bytes[i..].starts_with(b"**")
            && let Some(end_rel) = s[i + 2..].find("**")
        {
            let inner = &s[i + 2..i + 2 + end_rel];
            if !inner.is_empty() {
                flush(&mut buf, &mut out);
                out.push(InlineTok {
                    text: inner.to_string(),
                    style: base.add_modifier(Modifier::BOLD),
                    link: None,
                });
                i += 2 + end_rel + 2;
                continue;
            }
        }

        // Italic *...* (not followed by space)
        if bytes[i] == b'*'
            && i + 1 < bytes.len()
            && bytes[i + 1] != b' '
            && bytes[i + 1] != b'*'
            && let Some(end_rel) = s[i + 1..].find('*')
        {
            let inner = &s[i + 1..i + 1 + end_rel];
            if !inner.is_empty() && !inner.ends_with(' ') {
                flush(&mut buf, &mut out);
                out.push(InlineTok {
                    text: inner.to_string(),
                    style: base.add_modifier(Modifier::ITALIC),
                    link: None,
                });
                i += 1 + end_rel + 1;
                continue;
            }
        }

        // Markdown link [label](url)
        if bytes[i] == b'['
            && !bytes[i..].starts_with(b"[[")
            && let Some(mid) = s[i + 1..].find("](")
            && let Some(end) = s[i + 1 + mid + 2..].find(')')
        {
            let label = &s[i + 1..i + 1 + mid];
            if !label.is_empty() && !label.contains('\n') {
                flush(&mut buf, &mut out);
                out.push(InlineTok {
                    text: label.to_string(),
                    style: Style::new()
                        .fg(p.accent.c())
                        .add_modifier(Modifier::UNDERLINED),
                    link: None,
                });
                i += 1 + mid + 2 + end + 1;
                continue;
            }
        }

        let ch = s[i..].chars().next().unwrap();
        buf.push(ch);
        i += ch.len_utf8();
    }

    flush(&mut buf, &mut out);
    out
}

type WrappedLine = (Vec<Span<'static>>, Vec<(usize, usize, String)>);

/// Word-wraps styled tokens to `max_w` display columns.
/// Returns `(spans, link_hits)` per wrapped line.
fn wrap_styled(tokens: Vec<InlineTok>, max_w: usize, _indent: usize) -> Vec<WrappedLine> {
    let max_w = max_w.max(8);
    // Split plain tokens into word/space pieces; keep links & inline code atomic unless wider than max_w.
    let mut pieces: Vec<InlineTok> = Vec::new();
    for tok in tokens {
        if tok.link.is_some() || tok.style.bg.is_some() {
            pieces.push(tok);
        } else {
            let mut cur = String::new();
            let mut in_ws = false;
            for ch in tok.text.chars() {
                let ws = ch.is_whitespace();
                if !cur.is_empty() && ws != in_ws {
                    pieces.push(InlineTok {
                        text: std::mem::take(&mut cur),
                        style: tok.style,
                        link: None,
                    });
                }
                in_ws = ws;
                cur.push(ch);
            }
            if !cur.is_empty() {
                pieces.push(InlineTok {
                    text: cur,
                    style: tok.style,
                    link: None,
                });
            }
        }
    }

    let mut lines: Vec<WrappedLine> = Vec::new();
    let mut cur_spans: Vec<Span<'static>> = Vec::new();
    let mut cur_hits: Vec<(usize, usize, String)> = Vec::new();
    let mut cur_w = 0usize;

    for piece in pieces {
        let pw = piece.text.width();
        let is_ws = piece.text.chars().all(char::is_whitespace);

        if cur_w == 0 && is_ws {
            continue;
        }
        if cur_w > 0 && cur_w + pw > max_w {
            lines.push((
                std::mem::take(&mut cur_spans),
                std::mem::take(&mut cur_hits),
            ));
            cur_w = 0;
            if is_ws {
                continue;
            }
        }

        if pw > max_w {
            // Hard-wrap a single long word/URL
            for chunk in wrap_plain(&piece.text, max_w) {
                let cw = chunk.width();
                if cur_w > 0 && cur_w + cw > max_w {
                    lines.push((
                        std::mem::take(&mut cur_spans),
                        std::mem::take(&mut cur_hits),
                    ));
                    cur_w = 0;
                }
                if let Some(target) = &piece.link {
                    cur_hits.push((cur_w, cur_w + cw, target.clone()));
                }
                cur_spans.push(Span::styled(chunk, piece.style));
                cur_w += cw;
            }
        } else {
            if let Some(target) = &piece.link {
                cur_hits.push((cur_w, cur_w + pw, target.clone()));
            }
            cur_spans.push(Span::styled(piece.text, piece.style));
            cur_w += pw;
        }
    }

    if !cur_spans.is_empty() || lines.is_empty() {
        lines.push((cur_spans, cur_hits));
    }
    lines
}

fn wrap_plain(s: &str, max_w: usize) -> Vec<String> {
    let max_w = max_w.max(4);
    if s.width() <= max_w {
        return vec![s.to_string()];
    }
    let mut out = Vec::new();
    let mut cur = String::new();
    let mut cur_w = 0usize;

    for word in s.split_inclusive(' ') {
        let ww = word.width();
        if cur_w + ww <= max_w {
            cur.push_str(word);
            cur_w += ww;
        } else if ww <= max_w {
            if !cur.is_empty() {
                out.push(cur.trim_end().to_string());
                cur.clear();
            }
            cur.push_str(word);
            cur_w = ww;
        } else {
            for ch in word.chars() {
                let cw = ch.width().unwrap_or(0);
                if cur_w + cw > max_w && !cur.is_empty() {
                    out.push(std::mem::take(&mut cur));
                    cur_w = 0;
                }
                cur.push(ch);
                cur_w += cw;
            }
        }
    }
    if !cur.is_empty() {
        out.push(cur.trim_end().to_string());
    }
    if out.is_empty() {
        out.push(String::new());
    }
    out
}

fn truncate_width(s: &str, max_w: usize) -> String {
    if s.width() <= max_w {
        return s.to_string();
    }
    let mut out = String::new();
    let mut w = 0usize;
    let limit = max_w.saturating_sub(1);
    for ch in s.chars() {
        let cw = ch.width().unwrap_or(0);
        if w + cw > limit {
            break;
        }
        out.push(ch);
        w += cw;
    }
    if max_w >= 1 {
        out.push('…');
    }
    out
}

fn is_blank_line(line: Option<&Line>) -> bool {
    line.is_some_and(|l| l.spans.is_empty() || l.spans.iter().all(|s| s.content.trim().is_empty()))
}

fn is_hr(s: &str) -> bool {
    if s.len() < 3 {
        return false;
    }
    let chars: Vec<char> = s.chars().filter(|c| !c.is_whitespace()).collect();
    chars.len() >= 3
        && chars
            .iter()
            .all(|&c| c == chars[0] && matches!(c, '-' | '*' | '_'))
}

fn parse_list_item(raw: &str) -> Option<(usize, String, &str)> {
    let indent = raw.bytes().take_while(|&b| b == b' ').count();
    let trimmed = &raw[indent..];
    for bullet in ["- ", "* ", "+ "] {
        if let Some(rest) = trimmed.strip_prefix(bullet) {
            return Some((indent, "•".to_string(), rest));
        }
    }
    let digits = trimmed.bytes().take_while(|b| b.is_ascii_digit()).count();
    if digits > 0 && digits <= 4 {
        let after = &trimmed[digits..];
        if let Some(rest) = after
            .strip_prefix(". ")
            .or_else(|| after.strip_prefix(") "))
        {
            return Some((indent, format!("{}.", &trimmed[..digits]), rest));
        }
    }
    None
}

fn is_table_sep(s: &str) -> bool {
    s.starts_with('|')
        && s.contains('-')
        && s.chars().all(|c| matches!(c, '|' | '-' | ':' | ' ' | '\t'))
}

fn split_table_row(s: &str) -> Vec<String> {
    let inner = s.trim().trim_start_matches('|').trim_end_matches('|');
    inner.split('|').map(|c| c.trim().to_string()).collect()
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::theme::THEMES;
    use crate::wiki::parse_page;

    #[test]
    fn renders_headings_code_tables_and_wikilink_hits() {
        let md = "---\ntitle: Demo\nsummary: Short summary\nkind: tool\nupdated: 2026-12-01\n---\n\n# Intro\nSee [[other#details]] and [[missing]].\n\n## Table\n| Col A | Col B |\n|---|---|\n| 1 | 2 |\n\n```rust\nfn main() {}\n```\n";
        let p1 = parse_page("demo".into(), md, false);
        let p2 = parse_page(
            "other".into(),
            "---\ntitle: Other\nkind: topic\n---\nHi.\n",
            false,
        );
        let mut store = WikiStore {
            pages: vec![p1.clone(), p2],
            ..Default::default()
        };
        store.rebuild_indices();

        let rendered = render_article(&p1, &store, false, 80, &THEMES[0].palette);
        assert_eq!(rendered.heading_lines.len(), 2);
        assert!(rendered.heading_lines[1] > rendered.heading_lines[0]);
        assert!(rendered.link_hits.iter().any(|h| h.target == "other"));
        assert!(rendered.link_hits.iter().any(|h| h.target == "missing"));
        let flat: String = rendered
            .lines
            .iter()
            .map(|l| {
                l.spans
                    .iter()
                    .map(|s| s.content.as_ref())
                    .collect::<String>()
            })
            .collect::<Vec<_>>()
            .join("\n");
        assert!(flat.contains("┌─ rust"));
        assert!(flat.contains("Col A"));
    }
}
