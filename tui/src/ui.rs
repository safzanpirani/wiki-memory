//! Ratatui rendering for wiki-tui, following the `ratatui-polish` design system:
//! single cohesive `Palette`, full-frame background paint, rounded focus-aware panels,
//! gliding selection highlights, right-border scroll tracks, context-aware footer hints,
//! animated toasts with lifetime bars, and dimmed animated modals.

use crate::app::{App, Click, Focus, InspectorTab, Modal, ToastKind};
use crate::theme::{Palette, Rgb, THEMES};
use crate::wiki::KindFilter;
use ratatui::Frame;
use ratatui::layout::{Constraint, Direction, Layout, Rect};
use ratatui::style::{Color, Modifier, Style};
use ratatui::text::{Line, Span};
use ratatui::widgets::{Block, BorderType, Borders, Clear, Paragraph};
use std::time::{Duration, Instant};
use unicode_width::{UnicodeWidthChar, UnicodeWidthStr};

const TRANSITION: Duration = Duration::from_millis(16);

fn ease_out(t: f32) -> f32 {
    let t = t.clamp(0.0, 1.0);
    1.0 - (1.0 - t).powi(3)
}

fn progress(since: Instant, ms: u64) -> f32 {
    (since.elapsed().as_secs_f32() * 1000.0 / ms as f32).clamp(0.0, 1.0)
}

fn blink(app: &mut App) -> bool {
    let e = app.started.elapsed().as_millis() as u64;
    app.animate(Duration::from_millis(530 - e % 530));
    (e / 530).is_multiple_of(2)
}

fn panel<'a>(p: &Palette, title: Line<'a>, focused: bool) -> Block<'a> {
    Block::default()
        .borders(Borders::ALL)
        .border_type(BorderType::Rounded)
        .border_style(if focused {
            p.accent.fg()
        } else {
            p.border.fg()
        })
        .style(Style::new().bg(p.background.c()).fg(p.text.c()))
        .title(title)
}

fn title_line(p: &Palette, t: impl Into<String>, focused: bool) -> Line<'static> {
    Line::from(Span::styled(
        format!(" {} ", t.into()),
        if focused { p.accent.fg() } else { p.dim.fg() }.add_modifier(Modifier::BOLD),
    ))
}

pub fn draw(f: &mut Frame, app: &mut App) {
    app.next_frame = None;
    app.hits.clear();

    let p = app.pal();
    let screen = f.area();

    // Paint the entire frame background with explicit Rgb so no Reset/ANSI colors leak.
    f.render_widget(
        Block::default().style(Style::new().bg(p.background.c()).fg(p.text.c())),
        screen,
    );

    if screen.width < 12 || screen.height < 6 {
        return;
    }

    let rows = Layout::default()
        .direction(Direction::Vertical)
        .constraints([
            Constraint::Length(1),
            Constraint::Min(3),
            Constraint::Length(1),
        ])
        .split(screen);

    draw_top_bar(f, app, &p, rows[0]);
    draw_main(f, app, &p, rows[1]);
    draw_footer(f, app, &p, rows[2]);
    draw_toasts(f, app, &p, rows[1]);

    if app.modal.is_some() {
        draw_modal(f, app, &p, screen);
    }
}

fn draw_top_bar(f: &mut Frame, app: &App, p: &Palette, area: Rect) {
    f.render_widget(
        Block::default().style(Style::new().bg(p.panel.c()).fg(p.text.c())),
        area,
    );

    let mut left: Vec<Span<'static>> = vec![
        Span::styled(
            " WIKI ",
            Style::new()
                .bg(p.accent.c())
                .fg(p.background.c())
                .add_modifier(Modifier::BOLD),
        ),
        Span::styled(" ", Style::new().bg(p.panel.c()).fg(p.dim.c())),
    ];

    if let Some(page) = app.current_page() {
        let kc = p.kind_color(&page.kind);
        left.push(Span::styled(
            format!(" {} ", page.kind),
            Style::new()
                .bg(p.panel.mix(kc, 0.22).c())
                .fg(kc.c())
                .add_modifier(Modifier::BOLD),
        ));
        left.push(Span::styled(
            " › ",
            Style::new().bg(p.panel.c()).fg(p.dim.c()),
        ));
        left.push(Span::styled(
            page.slug.clone(),
            Style::new()
                .bg(p.panel.c())
                .fg(p.text.c())
                .add_modifier(Modifier::BOLD),
        ));
    } else {
        left.push(Span::styled(
            "(no page selected)",
            Style::new().bg(p.panel.c()).fg(p.dim.c()),
        ));
    }

    let mut right: Vec<Span<'static>> = Vec::new();
    let (hpos, hlen) = app.history.position();
    if hlen > 1 {
        let back_s = if app.history.can_back() {
            Style::new().bg(p.panel.c()).fg(p.accent.c())
        } else {
            Style::new().bg(p.panel.c()).fg(p.border.c())
        };
        let fwd_s = if app.history.can_forward() {
            Style::new().bg(p.panel.c()).fg(p.accent.c())
        } else {
            Style::new().bg(p.panel.c()).fg(p.border.c())
        };
        right.push(Span::styled("‹", back_s));
        right.push(Span::styled(
            format!(" {hpos}/{hlen} "),
            Style::new().bg(p.panel.c()).fg(p.dim.c()),
        ));
        right.push(Span::styled("›  ", fwd_s));
    }

    if app.show_gated {
        right.push(Span::styled(
            " GATED ",
            Style::new()
                .bg(p.danger.mix(p.panel, 0.35).c())
                .fg(p.text.c())
                .add_modifier(Modifier::BOLD),
        ));
        right.push(Span::styled(
            " ",
            Style::new().bg(p.panel.c()).fg(p.dim.c()),
        ));
    }

    right.push(Span::styled(
        format!(
            "{} pages · {} inbox ",
            app.store.total_pages, app.store.total_inbox
        ),
        Style::new().bg(p.panel.c()).fg(p.dim.c()),
    ));

    let left_w: usize = left.iter().map(|s| s.content.width()).sum();
    let right_w: usize = right.iter().map(|s| s.content.width()).sum();
    let total_w = area.width as usize;

    let mut spans = Vec::new();
    if left_w + right_w < total_w {
        spans.extend(left);
        spans.push(Span::styled(
            " ".repeat(total_w - left_w - right_w),
            Style::new().bg(p.panel.c()).fg(p.dim.c()),
        ));
        spans.extend(right);
    } else {
        spans.extend(left);
    }

    f.render_widget(Paragraph::new(Line::from(spans)), area);
}

fn draw_main(f: &mut Frame, app: &mut App, p: &Palette, area: Rect) {
    app.sidebar_rect = Rect::default();
    app.article_rect = Rect::default();
    app.inspector_rect = Rect::default();

    let show_sidebar = app.sidebar_open && (area.width >= 64 || app.focus == Focus::Sidebar);
    let show_inspector = app.inspector_open && (area.width >= 100 || app.focus == Focus::Inspector);

    // On very narrow terminals, show only the active pane
    if area.width < 64 {
        match app.focus {
            Focus::Sidebar if app.sidebar_open => {
                app.sidebar_rect = area;
                draw_sidebar(f, app, p, area);
            }
            Focus::Inspector if app.inspector_open => {
                app.inspector_rect = area;
                draw_inspector(f, app, p, area);
            }
            _ => {
                app.article_rect = area;
                draw_article(f, app, p, area);
            }
        }
        return;
    }

    let side_w = if area.width >= 140 { 34 } else { 28 };
    let insp_w = if area.width >= 140 { 32 } else { 26 };

    match (show_sidebar, show_inspector) {
        (true, true) => {
            let cols = Layout::default()
                .direction(Direction::Horizontal)
                .constraints([
                    Constraint::Length(side_w),
                    Constraint::Min(32),
                    Constraint::Length(insp_w),
                ])
                .split(area);
            app.sidebar_rect = cols[0];
            app.article_rect = cols[1];
            app.inspector_rect = cols[2];
            draw_sidebar(f, app, p, cols[0]);
            draw_article(f, app, p, cols[1]);
            draw_inspector(f, app, p, cols[2]);
        }
        (true, false) => {
            let cols = Layout::default()
                .direction(Direction::Horizontal)
                .constraints([Constraint::Length(side_w), Constraint::Min(32)])
                .split(area);
            app.sidebar_rect = cols[0];
            app.article_rect = cols[1];
            draw_sidebar(f, app, p, cols[0]);
            draw_article(f, app, p, cols[1]);
        }
        (false, true) => {
            let cols = Layout::default()
                .direction(Direction::Horizontal)
                .constraints([Constraint::Min(32), Constraint::Length(insp_w)])
                .split(area);
            app.article_rect = cols[0];
            app.inspector_rect = cols[1];
            draw_article(f, app, p, cols[0]);
            draw_inspector(f, app, p, cols[1]);
        }
        (false, false) => {
            app.article_rect = area;
            draw_article(f, app, p, area);
        }
    }
}

fn draw_sidebar(f: &mut Frame, app: &mut App, p: &Palette, area: Rect) {
    let focused = app.focus == Focus::Sidebar;
    let title = format!("Index ({})", app.filtered.len());
    let blk = panel(p, title_line(p, title, focused), focused);
    let inner = blk.inner(area);
    f.render_widget(blk, area);

    if inner.height < 4 || inner.width < 8 {
        return;
    }

    let chunks = Layout::default()
        .direction(Direction::Vertical)
        .constraints([
            Constraint::Length(1), // kind filter strip
            Constraint::Length(1), // search bar
            Constraint::Length(1), // divider
            Constraint::Min(1),    // page list
        ])
        .split(inner);

    // 1. Kind filter pills (horizontally scrolled around active kind if narrow)
    draw_kind_strip(f, app, p, chunks[0]);

    // 2. Search bar
    app.hits.push((chunks[1], Click::SearchBar));
    let search_line = if app.searching {
        let caret = if blink(app) { "▏" } else { " " };
        Line::from(vec![
            Span::styled(
                " / ",
                Style::new()
                    .bg(p.accent.c())
                    .fg(p.background.c())
                    .add_modifier(Modifier::BOLD),
            ),
            Span::styled(
                format!(" {}", app.query),
                Style::new().bg(p.panel.c()).fg(p.text.c()),
            ),
            Span::styled(caret, Style::new().bg(p.panel.c()).fg(p.accent.c())),
        ])
    } else if !app.query.is_empty() {
        Line::from(vec![
            Span::styled(
                " / ",
                Style::new()
                    .bg(p.selected.c())
                    .fg(p.accent.c())
                    .add_modifier(Modifier::BOLD),
            ),
            Span::styled(
                format!(" {}", app.query),
                Style::new().bg(p.background.c()).fg(p.text.c()),
            ),
        ])
    } else {
        Line::from(vec![
            Span::styled(" / ", p.dim.fg()),
            Span::styled("search titles & body…", p.dim.fg()),
        ])
    };
    let search_bg = if app.searching { p.panel } else { p.background };
    f.render_widget(
        Paragraph::new(search_line).style(Style::new().bg(search_bg.c()).fg(p.text.c())),
        chunks[1],
    );

    // 3. Thin divider
    f.render_widget(
        Paragraph::new(Line::from(Span::styled(
            "─".repeat(chunks[2].width as usize),
            p.border.fg(),
        ))),
        chunks[2],
    );

    // 4. Scrollable page list with gliding highlight
    let list_area = chunks[3];
    let visible = list_area.height as usize;
    let total = app.filtered.len();

    if total == 0 {
        let msg = if !app.query.is_empty() {
            "No matching pages"
        } else {
            "No pages in this filter"
        };
        f.render_widget(
            Paragraph::new(Line::from(Span::styled(format!(" {msg}"), p.dim.fg()))),
            list_area,
        );
        return;
    }

    if app.sidebar_sel < app.sidebar_off {
        app.sidebar_off = app.sidebar_sel;
    } else if app.sidebar_sel >= app.sidebar_off + visible {
        app.sidebar_off = app.sidebar_sel + 1 - visible;
    }

    let list_key = (app.kind as u64) << 32 ^ (total as u64);
    if app.sidebar_glide.toward(list_key, app.sidebar_sel as f32) {
        app.animate(TRANSITION);
    }

    let w = list_area.width as usize;
    for row in 0..visible {
        let idx = app.sidebar_off + row;
        if idx >= total {
            break;
        }
        let page_idx = app.filtered[idx];
        let page = &app.store.pages[page_idx];
        let row_rect = Rect {
            x: list_area.x,
            y: list_area.y + row as u16,
            width: list_area.width,
            height: 1,
        };
        app.hits.push((row_rect, Click::SidebarRow(idx)));

        let badge = kind_badge(&page.kind);
        let badge_col = p.kind_color(&page.kind);
        let date_short = page.updated.get(5..10).unwrap_or(&page.updated);
        let gated_tag = if page.is_gated() { "G " } else { "" };

        // Layout: "  [BADGE] Title... MM-DD"
        let left_prefix_w = 2 + badge.width() + 1 + gated_tag.width();
        let right_w = if date_short.is_empty() {
            0
        } else {
            date_short.width() + 1
        };
        let title_budget = w.saturating_sub(left_prefix_w + right_w + 1);
        let display_name = truncate_w(&page.title, title_budget);
        let pad = w.saturating_sub(left_prefix_w + display_name.width() + right_w);

        let is_current = app.current_slug.as_deref() == Some(page.slug.as_str());
        let title_style = if is_current {
            Style::new().fg(p.text.c()).add_modifier(Modifier::BOLD)
        } else {
            p.text.fg()
        };

        let mut spans = vec![
            Span::styled("  ", p.text.fg()),
            Span::styled(
                badge,
                Style::new().fg(badge_col.c()).add_modifier(Modifier::BOLD),
            ),
            Span::styled(" ", p.text.fg()),
        ];
        if !gated_tag.is_empty() {
            spans.push(Span::styled(
                gated_tag,
                Style::new().fg(p.danger.c()).add_modifier(Modifier::BOLD),
            ));
        }
        spans.push(Span::styled(display_name, title_style));
        if pad > 0 {
            spans.push(Span::styled(" ".repeat(pad), p.dim.fg()));
        }
        if !date_short.is_empty() {
            spans.push(Span::styled(format!(" {date_short}"), p.dim.fg()));
        }
        f.render_widget(Paragraph::new(Line::from(spans)), row_rect);
    }

    // Gliding highlight overlay
    let hy = list_area.y as i32 + (app.sidebar_glide.pos - app.sidebar_off as f32).round() as i32;
    highlight_row(f, p, list_area, hy, focused);

    // Scroll track on panel's right border
    scrollbar(
        f,
        p,
        (area.x + area.width - 1, list_area.y, list_area.height),
        total,
        visible,
        app.sidebar_off,
    );
}

fn draw_kind_strip(f: &mut Frame, app: &mut App, p: &Palette, area: Rect) {
    let mut x = area.x;
    let right = area.x + area.width;
    let active_idx = KindFilter::ALL
        .iter()
        .position(|&k| k == app.kind)
        .unwrap_or(0);

    // Start from active_idx if it wouldn't otherwise fit
    let mut start = 0usize;
    loop {
        let mut sim_x = area.x;
        let mut active_fits = false;
        for (i, &k) in KindFilter::ALL.iter().enumerate().skip(start) {
            let lbl = if i == active_idx {
                k.label()
            } else {
                k.short()
            };
            let pw = (lbl.width() + 2) as u16;
            if i == active_idx && sim_x + pw <= right {
                active_fits = true;
            }
            sim_x = sim_x.saturating_add(pw + 1);
        }
        if active_fits || start >= active_idx {
            break;
        }
        start += 1;
    }

    for &k in KindFilter::ALL.iter().skip(start) {
        let active = k == app.kind;
        let lbl = if active { k.label() } else { k.short() };
        let pill = format!(" {lbl} ");
        let pw = pill.width() as u16;
        if x + pw > right {
            break;
        }
        let rect = Rect {
            x,
            y: area.y,
            width: pw,
            height: 1,
        };
        let style = if active {
            let kc = if k == KindFilter::All {
                p.accent
            } else {
                p.kind_color(k.label())
            };
            Style::new()
                .bg(kc.c())
                .fg(p.background.c())
                .add_modifier(Modifier::BOLD)
        } else {
            Style::new().bg(p.panel.c()).fg(p.dim.c())
        };
        f.render_widget(Paragraph::new(Line::from(Span::styled(pill, style))), rect);
        app.hits.push((rect, Click::Kind(k)));
        x = x.saturating_add(pw + 1);
    }
}

fn draw_article(f: &mut Frame, app: &mut App, p: &Palette, area: Rect) {
    let focused = app.focus == Focus::Article;
    app.hits.push((area, Click::ArticlePane));

    let inner_w = area.width.saturating_sub(2);
    let inner_h = area.height.saturating_sub(2) as usize;
    app.article_viewport_h = inner_h;

    if inner_w < 8 || inner_h == 0 {
        return;
    }

    app.ensure_rendered(inner_w);
    let total = app.article_cache.lines.len();
    let max_scroll = total.saturating_sub(inner_h);
    if app.article_scroll > max_scroll {
        app.article_scroll = max_scroll;
    }

    let pct = if total <= inner_h {
        "All".to_string()
    } else if app.article_scroll == 0 {
        "Top".to_string()
    } else if app.article_scroll >= max_scroll {
        "Bot".to_string()
    } else {
        format!("{}%", (app.article_scroll * 100) / max_scroll.max(1))
    };

    let title_text = match app.current_page() {
        Some(pg) => format!("Article · {} ({pct})", pg.slug),
        None => "Article".to_string(),
    };
    let blk = panel(p, title_line(p, title_text, focused), focused);
    let inner = blk.inner(area);
    f.render_widget(blk, area);

    if total == 0 {
        let msg = "Select a page from the index, or press / to search.";
        f.render_widget(
            Paragraph::new(Line::from(Span::styled(format!(" {msg}"), p.dim.fg()))),
            inner,
        );
        return;
    }

    let end = (app.article_scroll + inner_h).min(total);
    let slice: Vec<Line<'static>> = app.article_cache.lines[app.article_scroll..end].to_vec();
    f.render_widget(
        Paragraph::new(slice).style(Style::new().bg(p.background.c()).fg(p.text.c())),
        inner,
    );

    // Register clickable [[wikilinks]] in visible lines
    for hit in &app.article_cache.link_hits {
        if hit.line >= app.article_scroll && hit.line < end {
            let y = inner.y + (hit.line - app.article_scroll) as u16;
            let x = inner.x + hit.col_start;
            let w = hit.col_end.saturating_sub(hit.col_start);
            if w > 0 && x < inner.x + inner.width {
                let clamped_w = w.min((inner.x + inner.width).saturating_sub(x));
                app.hits.push((
                    Rect {
                        x,
                        y,
                        width: clamped_w,
                        height: 1,
                    },
                    Click::ArticleLink(hit.target.clone()),
                ));
            }
        }
    }

    scrollbar(
        f,
        p,
        (area.x + area.width - 1, inner.y, inner.height),
        total,
        inner_h,
        app.article_scroll,
    );
}

fn draw_inspector(f: &mut Frame, app: &mut App, p: &Palette, area: Rect) {
    let focused = app.focus == Focus::Inspector;
    let blk = panel(p, title_line(p, "Links & Outline", focused), focused);
    let inner = blk.inner(area);
    f.render_widget(blk, area);

    if inner.height < 4 || inner.width < 10 {
        return;
    }

    let chunks = Layout::default()
        .direction(Direction::Vertical)
        .constraints([
            Constraint::Length(1), // tab bar
            Constraint::Length(1), // divider
            Constraint::Min(1),    // items
        ])
        .split(inner);

    let slug = app.current_slug.clone().unwrap_or_default();
    let links = app.store.visible_links(&slug, app.show_gated);
    let backs = app.store.visible_backlinks(&slug, app.show_gated);
    let headings = app
        .store
        .get(&slug)
        .map(|pg| pg.headings.clone())
        .unwrap_or_default();

    // Tab strip (compact labels when narrow so all 3 tabs stay visible)
    let mut tx = chunks[0].x;
    let tright = chunks[0].x + chunks[0].width;
    let tab_counts = [links.len(), backs.len(), headings.len()];
    let compact = chunks[0].width < 36;
    for (tab, cnt) in InspectorTab::ALL.iter().zip(tab_counts) {
        let active = *tab == app.inspector_tab;
        let name = if compact {
            match tab {
                InspectorTab::Links => "Lnk",
                InspectorTab::Backlinks => "Back",
                InspectorTab::Outline => "Out",
            }
        } else {
            tab.label()
        };
        let lbl = format!(" {name} {cnt} ");
        let lw = lbl.width() as u16;
        if tx + lw > tright {
            break;
        }
        let rect = Rect {
            x: tx,
            y: chunks[0].y,
            width: lw,
            height: 1,
        };
        let style = if active {
            Style::new()
                .bg(p.selected.c())
                .fg(p.accent.c())
                .add_modifier(Modifier::BOLD)
        } else {
            Style::new().bg(p.background.c()).fg(p.dim.c())
        };
        f.render_widget(Paragraph::new(Line::from(Span::styled(lbl, style))), rect);
        app.hits.push((rect, Click::InspectorTab(*tab)));
        tx = tx.saturating_add(lw);
    }

    // Divider
    f.render_widget(
        Paragraph::new(Line::from(Span::styled(
            "─".repeat(chunks[1].width as usize),
            p.border.fg(),
        ))),
        chunks[1],
    );

    // Items list
    let list_area = chunks[2];
    let visible = list_area.height as usize;
    let total = match app.inspector_tab {
        InspectorTab::Links => links.len(),
        InspectorTab::Backlinks => backs.len(),
        InspectorTab::Outline => headings.len(),
    };

    if total == 0 {
        let empty_msg = match app.inspector_tab {
            InspectorTab::Links => "No outgoing links",
            InspectorTab::Backlinks => "No backlinks",
            InspectorTab::Outline => "No headings",
        };
        f.render_widget(
            Paragraph::new(Line::from(Span::styled(
                format!(" {empty_msg}"),
                p.dim.fg(),
            ))),
            list_area,
        );
        return;
    }

    if app.inspector_sel >= total {
        app.inspector_sel = total - 1;
    }
    if app.inspector_sel < app.inspector_off {
        app.inspector_off = app.inspector_sel;
    } else if app.inspector_sel >= app.inspector_off + visible {
        app.inspector_off = app.inspector_sel + 1 - visible;
    }

    let gkey = ((app.inspector_tab as u64) << 40) ^ (total as u64);
    if app.inspector_glide.toward(gkey, app.inspector_sel as f32) {
        app.animate(TRANSITION);
    }

    let w = list_area.width as usize;
    for row in 0..visible {
        let idx = app.inspector_off + row;
        if idx >= total {
            break;
        }
        let row_rect = Rect {
            x: list_area.x,
            y: list_area.y + row as u16,
            width: list_area.width,
            height: 1,
        };
        app.hits.push((row_rect, Click::InspectorRow(idx)));

        let line = match app.inspector_tab {
            InspectorTab::Links => {
                let (target, exists) = &links[idx];
                let icon = if *exists { "→ " } else { "× " };
                let col = if *exists {
                    p.wikilink()
                } else {
                    p.broken_link()
                };
                let txt = truncate_w(target, w.saturating_sub(4));
                Line::from(vec![
                    Span::styled("  ", p.text.fg()),
                    Span::styled(icon, col.fg()),
                    Span::styled(txt, if *exists { p.text.fg() } else { p.dim.fg() }),
                ])
            }
            InspectorTab::Backlinks => {
                let src = &backs[idx];
                let txt = truncate_w(src, w.saturating_sub(4));
                Line::from(vec![
                    Span::styled("  ", p.text.fg()),
                    Span::styled("← ", p.success.fg()),
                    Span::styled(txt, p.text.fg()),
                ])
            }
            InspectorTab::Outline => {
                let h = &headings[idx];
                let indent = match h.level {
                    1 => 0,
                    2 => 2,
                    _ => 4,
                };
                let marker = match h.level {
                    1 => "▪ ",
                    2 => "§ ",
                    _ => "· ",
                };
                let col = match h.level {
                    1 => p.heading_1(),
                    2 => p.heading_2(),
                    _ => p.heading_3(),
                };
                let txt = truncate_w(&h.text, w.saturating_sub(4 + indent));
                Line::from(vec![
                    Span::styled(" ".repeat(2 + indent), p.text.fg()),
                    Span::styled(marker, col.fg()),
                    Span::styled(txt, p.text.fg()),
                ])
            }
        };
        f.render_widget(Paragraph::new(line), row_rect);
    }

    let hy =
        list_area.y as i32 + (app.inspector_glide.pos - app.inspector_off as f32).round() as i32;
    highlight_row(f, p, list_area, hy, focused);

    scrollbar(
        f,
        p,
        (area.x + area.width - 1, list_area.y, list_area.height),
        total,
        visible,
        app.inspector_off,
    );
}

fn draw_footer(f: &mut Frame, app: &mut App, p: &Palette, area: Rect) {
    f.render_widget(
        Block::default().style(Style::new().bg(p.panel.c()).fg(p.text.c())),
        area,
    );

    if app.searching {
        let caret = if blink(app) { "▏" } else { " " };
        let line = Line::from(vec![
            Span::styled(
                " filter ",
                Style::new()
                    .bg(p.accent.c())
                    .fg(p.background.c())
                    .add_modifier(Modifier::BOLD),
            ),
            Span::styled(" › ", Style::new().bg(p.panel.c()).fg(p.dim.c())),
            Span::styled(
                app.query.clone(),
                Style::new().bg(p.panel.c()).fg(p.text.c()),
            ),
            Span::styled(caret, Style::new().bg(p.panel.c()).fg(p.accent.c())),
            Span::styled(
                "   Enter open · ↑/↓ select · Esc clear",
                Style::new().bg(p.panel.c()).fg(p.dim.c()),
            ),
        ]);
        f.render_widget(Paragraph::new(line), area);
        return;
    }

    let segs = help_segments(app);
    let theme_lbl = format!(" {} ", THEMES[app.theme_idx % THEMES.len()].label);
    let right_reserve = theme_lbl.width() + 2;
    let budget = (area.width as usize).saturating_sub(right_reserve + 1);

    let mut spans: Vec<Span<'static>> = vec![Span::styled(
        " ",
        Style::new().bg(p.panel.c()).fg(p.dim.c()),
    )];
    let mut used = 1usize;
    for (idx, (k, lbl)) in segs.iter().enumerate() {
        let sep = if idx == 0 { "" } else { " · " };
        let need = sep.width() + k.width() + 1 + lbl.width();
        if used + need > budget {
            break;
        }
        if !sep.is_empty() {
            spans.push(Span::styled(
                sep,
                Style::new().bg(p.panel.c()).fg(p.border.c()),
            ));
        }
        spans.push(Span::styled(
            *k,
            Style::new()
                .bg(p.panel.c())
                .fg(p.accent.c())
                .add_modifier(Modifier::BOLD),
        ));
        spans.push(Span::styled(
            format!(" {lbl}"),
            Style::new().bg(p.panel.c()).fg(p.dim.c()),
        ));
        used += need;
    }

    let total_w = area.width as usize;
    if used + theme_lbl.width() <= total_w {
        spans.push(Span::styled(
            " ".repeat(total_w - used - theme_lbl.width()),
            Style::new().bg(p.panel.c()).fg(p.dim.c()),
        ));
        spans.push(Span::styled(
            theme_lbl,
            Style::new().bg(p.panel.c()).fg(p.dim.c()),
        ));
    }

    f.render_widget(Paragraph::new(Line::from(spans)), area);
}

pub fn help_segments(app: &App) -> Vec<(&'static str, &'static str)> {
    let mut v = match app.focus {
        Focus::Sidebar => vec![
            ("j/k", "move"),
            ("h/l", "kind"),
            ("Enter", "open"),
            ("/", "search"),
            ("Tab", "pane"),
        ],
        Focus::Article => vec![
            ("j/k", "scroll"),
            ("C-d/u", "page"),
            ("[/]", "history"),
            ("b", "backlinks"),
            ("o", "outline"),
            ("Tab", "pane"),
        ],
        Focus::Inspector => vec![
            ("j/k", "move"),
            ("h/l", "tab"),
            ("Enter", "jump"),
            ("[/]", "history"),
            ("Tab", "pane"),
        ],
    };
    v.push(("?", "help"));
    v.push(("q", "quit"));
    v.push(("s", "sidebar"));
    v.push(("g", "gated"));
    v.push(("t", "theme"));
    v.push(("r", "reload"));
    v
}

fn draw_toasts(f: &mut Frame, app: &mut App, p: &Palette, area: Rect) {
    if app.toasts.is_empty() || area.width < 24 || area.height < 4 {
        return;
    }
    let toasts = app.toasts.clone();
    let mut bottom = area.y + area.height;
    let right = area.x + area.width;

    for toast in toasts.iter().rev() {
        if bottom < area.y + 3 {
            break;
        }
        let age = toast.born.elapsed().as_secs_f32();
        let life = toast.kind.lifetime().as_secs_f32();
        if age >= life {
            continue;
        }
        let enter = ease_out(age / 0.22);
        let exit = 1.0 - ((age - (life - 0.5)) / 0.5).clamp(0.0, 1.0);
        if enter < 1.0 || exit < 1.0 {
            app.animate(TRANSITION);
        } else {
            app.animate(Duration::from_millis(150));
        }

        let (icon, base_col) = match toast.kind {
            ToastKind::Success => ("✓", p.success),
            ToastKind::Warning => ("!", p.warning),
            ToastKind::Error => ("✗", p.danger),
            ToastKind::Info => ("›", p.accent),
        };
        let fg = p.panel.mix(p.text, exit);
        let edge = p.panel.mix(base_col, exit);

        let content_w = (toast.text.width() + 6).min(area.width.saturating_sub(4) as usize);
        let w = content_w.max(16) as u16;
        let slide = ((1.0 - enter) * (w as f32 + 2.0)).round() as u16;
        let x = right.saturating_sub(w + 1).saturating_add(slide);
        let y = bottom - 3;
        bottom = y;

        if x >= right {
            continue;
        }
        let vis_w = w.min(right.saturating_sub(x));
        let rect = Rect {
            x,
            y,
            width: vis_w,
            height: 3,
        };
        f.render_widget(Clear, rect);
        let blk = Block::default()
            .borders(Borders::ALL)
            .border_type(BorderType::Rounded)
            .border_style(edge.fg())
            .style(Style::new().bg(p.panel.c()).fg(fg.c()));
        let inner = blk.inner(rect);
        f.render_widget(blk, rect);

        let msg = truncate_w(&toast.text, inner.width.saturating_sub(3) as usize);
        f.render_widget(
            Paragraph::new(Line::from(vec![
                Span::styled(
                    format!(" {icon} "),
                    Style::new()
                        .bg(p.panel.c())
                        .fg(edge.c())
                        .add_modifier(Modifier::BOLD),
                ),
                Span::styled(msg, Style::new().bg(p.panel.c()).fg(fg.c())),
            ])),
            inner,
        );

        // Lifetime bar along bottom border
        let frac = (1.0 - age / life).clamp(0.0, 1.0);
        let bar_w = ((vis_w.saturating_sub(2) as f32) * frac).round() as u16;
        let buf = f.buffer_mut();
        for dx in 0..bar_w {
            let cx = rect.x + 1 + dx;
            let cy = rect.y + 2;
            if cx < rect.x + rect.width - 1 {
                buf[(cx, cy)]
                    .set_symbol("━")
                    .set_fg(edge.c())
                    .set_bg(p.panel.c());
            }
        }
    }
}

fn draw_modal(f: &mut Frame, app: &mut App, p: &Palette, screen: Rect) {
    let Some(modal) = app.modal.clone() else {
        return;
    };
    let opened = match &modal {
        Modal::Help { opened } | Modal::ThemePicker { opened, .. } => *opened,
    };

    let t_dim = ease_out(progress(opened, 200));
    let t_border = ease_out(progress(opened, 220));
    if opened.elapsed() < Duration::from_millis(250) {
        app.animate(TRANSITION);
    }

    dim_region(f, screen, p, 0.35 * t_dim);
    app.hits.push((screen, Click::ModalBackdrop));

    let border_col = p.border.mix(p.accent, t_border);

    match modal {
        Modal::Help { .. } => {
            let rect = modal_rect(screen, 66, 22, opened);
            app.hits.push((rect, Click::ModalInner));
            f.render_widget(Clear, rect);
            let blk = Block::default()
                .borders(Borders::ALL)
                .border_type(BorderType::Rounded)
                .border_style(border_col.fg())
                .style(Style::new().bg(p.panel.c()).fg(p.text.c()))
                .title(Line::from(Span::styled(
                    " Keybindings ",
                    Style::new()
                        .bg(p.panel.c())
                        .fg(p.accent.c())
                        .add_modifier(Modifier::BOLD),
                )));
            let inner = blk.inner(rect);
            f.render_widget(blk, rect);

            let rows = [
                ("j / k, ↑ / ↓", "Move selection or scroll article"),
                ("Ctrl-d / Ctrl-u", "Half-page scroll down / up"),
                ("PgDn / PgUp", "Page scroll down / up"),
                ("Home / G", "Jump to top / bottom"),
                ("Tab / Shift-Tab", "Switch focus: Sidebar · Article · Links"),
                (
                    "h / l, ← / →",
                    "Cycle kind filter (Sidebar) or tab (Inspector)",
                ),
                ("1 – 8", "Quick filter: All, project, tool, machine…"),
                ("Enter", "Open page, follow link, or jump to heading"),
                ("Backspace / [", "Go back in visit history"),
                ("]", "Go forward in visit history"),
                ("/", "Fuzzy search titles, slugs, summaries & body"),
                ("s", "Toggle left index sidebar"),
                ("b / o", "Toggle/focus Backlinks or Outline drawer"),
                ("g", "Toggle gated pages visibility"),
                ("r", "Reload wiki from disk"),
                ("t / F2", "Open theme picker (live preview)"),
                ("? / Esc", "Toggle help / close modal or clear search"),
                ("q / Ctrl-c", "Quit wiki-tui"),
            ];

            let lines: Vec<Line<'static>> = rows
                .iter()
                .map(|(k, desc)| {
                    Line::from(vec![
                        Span::styled(
                            format!("  {:17}", k),
                            Style::new()
                                .bg(p.panel.c())
                                .fg(p.accent.c())
                                .add_modifier(Modifier::BOLD),
                        ),
                        Span::styled(*desc, Style::new().bg(p.panel.c()).fg(p.text.c())),
                    ])
                })
                .collect();
            f.render_widget(
                Paragraph::new(lines).style(Style::new().bg(p.panel.c()).fg(p.text.c())),
                inner,
            );
        }
        Modal::ThemePicker { sel, .. } => {
            let h = (THEMES.len() as u16 + 4).min(screen.height.saturating_sub(2));
            let rect = modal_rect(screen, 48, h, opened);
            app.hits.push((rect, Click::ModalInner));
            f.render_widget(Clear, rect);
            let blk = Block::default()
                .borders(Borders::ALL)
                .border_type(BorderType::Rounded)
                .border_style(border_col.fg())
                .style(Style::new().bg(p.panel.c()).fg(p.text.c()))
                .title(Line::from(Span::styled(
                    " Theme Picker (Enter apply · Esc cancel) ",
                    Style::new()
                        .bg(p.panel.c())
                        .fg(p.accent.c())
                        .add_modifier(Modifier::BOLD),
                )));
            let inner = blk.inner(rect);
            f.render_widget(blk, rect);

            if app.modal_glide.toward(0x7468_656d, sel as f32) {
                app.animate(TRANSITION);
            }

            for (i, theme) in THEMES.iter().enumerate() {
                if i as u16 >= inner.height {
                    break;
                }
                let row_rect = Rect {
                    x: inner.x,
                    y: inner.y + i as u16,
                    width: inner.width,
                    height: 1,
                };
                app.hits.push((row_rect, Click::ThemeRow(i)));
                let tp = &theme.palette;
                let line = Line::from(vec![
                    Span::styled("  ", Style::new().bg(p.panel.c()).fg(p.text.c())),
                    Span::styled("█", Style::new().bg(p.panel.c()).fg(tp.background.c())),
                    Span::styled("█", Style::new().bg(p.panel.c()).fg(tp.accent.c())),
                    Span::styled("█", Style::new().bg(p.panel.c()).fg(tp.success.c())),
                    Span::styled("█", Style::new().bg(p.panel.c()).fg(tp.warning.c())),
                    Span::styled("█ ", Style::new().bg(p.panel.c()).fg(tp.danger.c())),
                    Span::styled(
                        format!("{:<20}", theme.label),
                        Style::new().bg(p.panel.c()).fg(p.text.c()),
                    ),
                    Span::styled(theme.source, Style::new().bg(p.panel.c()).fg(p.dim.c())),
                ]);
                f.render_widget(Paragraph::new(line), row_rect);
            }

            let hy = inner.y as i32 + app.modal_glide.pos.round() as i32;
            highlight_row(f, p, inner, hy, true);
        }
    }
}

fn modal_rect(screen: Rect, w: u16, h: u16, opened: Instant) -> Rect {
    let t = ease_out(progress(opened, 170));
    let mw = (w.min(screen.width.saturating_sub(2)) as f32 * (0.85 + 0.15 * t))
        .round()
        .max(6.0) as u16;
    let mh = (h.min(screen.height.saturating_sub(2)) as f32 * (0.7 + 0.3 * t))
        .round()
        .max(4.0) as u16;
    Rect {
        x: screen.x + screen.width.saturating_sub(mw) / 2,
        y: screen.y + screen.height.saturating_sub(mh) / 3,
        width: mw,
        height: mh,
    }
}

fn dim_region(f: &mut Frame, area: Rect, p: &Palette, amount: f32) {
    let buf = f.buffer_mut();
    let black = Palette::black();
    for y in area.y..area.y + area.height {
        for x in area.x..area.x + area.width {
            let cell = &mut buf[(x, y)];
            if let Color::Rgb(r, g, b) = cell.fg {
                cell.set_fg(Rgb(r, g, b).mix(p.background, amount).c());
            }
            if let Color::Rgb(r, g, b) = cell.bg {
                cell.set_bg(Rgb(r, g, b).mix(black, amount * 0.5).c());
            }
        }
    }
}

fn highlight_row(f: &mut Frame, p: &Palette, area: Rect, y: i32, focused: bool) {
    if y < area.y as i32 || y >= (area.y + area.height) as i32 {
        return;
    }
    let y = y as u16;
    let bg = if focused {
        p.selected
    } else {
        p.background.mix(p.selected, 0.5)
    };
    let buf = f.buffer_mut();
    for x in area.x..area.x + area.width {
        buf[(x, y)].set_bg(bg.c());
    }
    if area.width > 0 {
        buf[(area.x, y)]
            .set_symbol("▌")
            .set_fg(if focused { p.accent.c() } else { p.border.c() })
            .set_bg(bg.c());
    }
}

fn scrollbar(
    f: &mut Frame,
    p: &Palette,
    (x, y, h): (u16, u16, u16),
    total: usize,
    visible: usize,
    off: usize,
) {
    if total <= visible || h == 0 {
        return;
    }
    let track = h as f32;
    let thumb = (track * visible as f32 / total as f32).max(1.0);
    let top = track * off as f32 / total as f32;
    let buf = f.buffer_mut();
    for i in 0..h {
        let on = (i as f32) >= top.floor() && (i as f32) < (top + thumb).ceil();
        buf[(x, y + i)]
            .set_symbol(if on { "┃" } else { "│" })
            .set_fg(if on {
                p.accent.mix(p.border, 0.35).c()
            } else {
                p.border.c()
            });
    }
}

fn kind_badge(kind: &str) -> &'static str {
    match kind {
        "project" => "PRJ",
        "tool" => "TOL",
        "machine" => "MCH",
        "topic" => "TOP",
        "feedback" => "FBK",
        "user" => "USR",
        "inbox" => "INB",
        _ => "DOC",
    }
}

fn truncate_w(s: &str, max_w: usize) -> String {
    if s.width() <= max_w {
        return s.to_string();
    }
    let mut out = String::new();
    let mut w = 0usize;
    let lim = max_w.saturating_sub(1);
    for ch in s.chars() {
        let cw = ch.width().unwrap_or(0);
        if w + cw > lim {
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

#[cfg(test)]
mod tests {
    use super::*;
    use crate::wiki::parse_page;
    use crossterm::event::{KeyCode, KeyEvent, KeyModifiers};
    use ratatui::Terminal;
    use ratatui::backend::TestBackend;
    use std::path::PathBuf;

    fn sample_app() -> App {
        let mut app = App::new(PathBuf::from("/nonexistent-wiki-test"), None, false, None);
        app.store.pages = vec![
            parse_page(
                "homelab".into(),
                "---\ntitle: Homelab Hub\nsummary: Home infra hub.\nkind: project\ntags: [infra]\nupdated: 2026-12-01\n---\n\n# Overview\nSee [[deploy]] for remote commands.\n\n## Details\n- Item one\n- Item two\n\n```bash\necho hello\n```\n",
                false,
            ),
            parse_page(
                "deploy".into(),
                "---\ntitle: Deploy CLI\nsummary: Remote runner.\nkind: tool\nupdated: 2026-11-28\n---\n\nUsed by [[homelab]].\n",
                false,
            ),
        ];
        app.store.total_pages = 2;
        app.store.rebuild_indices();
        app.refresh_filter();
        app.open_slug("homelab", true);
        app
    }

    #[test]
    fn every_cell_uses_rgb_colors_at_desktop_and_compact_sizes() {
        for (w, h) in [(180, 45), (80, 24)] {
            let mut app = sample_app();
            let mut term = Terminal::new(TestBackend::new(w, h)).unwrap();
            term.draw(|f| draw(f, &mut app)).unwrap();
            for cell in term.backend().buffer().content() {
                assert!(
                    matches!(cell.bg, Color::Rgb(..)) && matches!(cell.fg, Color::Rgb(..)),
                    "non-RGB cell at {w}x{h}: fg={:?} bg={:?} sym={:?}",
                    cell.fg,
                    cell.bg,
                    cell.symbol()
                );
            }
        }
    }

    #[test]
    fn help_and_theme_modals_keep_rgb_and_esc_restores_theme() {
        let mut app = sample_app();
        let orig = app.theme_idx;
        app.on_key(KeyEvent::new(KeyCode::Char('t'), KeyModifiers::NONE));
        app.on_key(KeyEvent::new(KeyCode::Down, KeyModifiers::NONE));
        assert_ne!(app.theme_idx, orig);

        let mut term = Terminal::new(TestBackend::new(120, 36)).unwrap();
        term.draw(|f| draw(f, &mut app)).unwrap();
        for cell in term.backend().buffer().content() {
            assert!(matches!(cell.bg, Color::Rgb(..)) && matches!(cell.fg, Color::Rgb(..)));
        }

        // Esc restores original theme
        app.on_key(KeyEvent::new(KeyCode::Esc, KeyModifiers::NONE));
        assert_eq!(app.theme_idx, orig);
        assert!(app.modal.is_none());
    }

    #[test]
    fn footer_shows_help_hint_and_toast_dedupes() {
        let mut app = sample_app();
        app.ok("Reloaded");
        app.ok("Reloaded");
        assert_eq!(app.toasts.len(), 1);

        let mut term = Terminal::new(TestBackend::new(120, 30)).unwrap();
        term.draw(|f| draw(f, &mut app)).unwrap();
        let buf = term.backend().buffer();
        let last_row: String = (0..120).map(|x| buf[(x, 29)].symbol()).collect();
        assert!(
            last_row.contains("? help"),
            "footer missing '? help': {last_row}"
        );
    }
}
