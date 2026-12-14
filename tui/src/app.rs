//! Application state, navigation history, glide animation, toasts, and input handling.

use crate::markdown::{RenderedArticle, render_article};
use crate::theme::{Palette, THEMES, find_theme};
use crate::wiki::{KindFilter, WikiPage, WikiStore};
use crossterm::event::{KeyCode, KeyEvent, KeyModifiers, MouseButton, MouseEvent, MouseEventKind};
use ratatui::layout::Rect;
use std::path::PathBuf;
use std::time::{Duration, Instant};

#[derive(Clone, Copy, PartialEq, Eq, Debug)]
pub enum Focus {
    Sidebar,
    Article,
    Inspector,
}

#[derive(Clone, Copy, PartialEq, Eq, Debug)]
pub enum InspectorTab {
    Links,
    Backlinks,
    Outline,
}

impl InspectorTab {
    pub const ALL: [InspectorTab; 3] = [
        InspectorTab::Links,
        InspectorTab::Backlinks,
        InspectorTab::Outline,
    ];

    pub const fn label(self) -> &'static str {
        match self {
            InspectorTab::Links => "Links",
            InspectorTab::Backlinks => "Backlinks",
            InspectorTab::Outline => "Outline",
        }
    }

    pub fn next(self) -> Self {
        match self {
            InspectorTab::Links => InspectorTab::Backlinks,
            InspectorTab::Backlinks => InspectorTab::Outline,
            InspectorTab::Outline => InspectorTab::Links,
        }
    }

    pub fn prev(self) -> Self {
        match self {
            InspectorTab::Links => InspectorTab::Outline,
            InspectorTab::Backlinks => InspectorTab::Links,
            InspectorTab::Outline => InspectorTab::Backlinks,
        }
    }
}

#[derive(Clone, Copy, PartialEq, Eq, Debug)]
pub enum ToastKind {
    Info,
    Success,
    Warning,
    Error,
}

impl ToastKind {
    pub fn lifetime(self) -> Duration {
        match self {
            ToastKind::Error | ToastKind::Warning => Duration::from_secs(7),
            ToastKind::Info | ToastKind::Success => {
                Duration::from_secs(3) + Duration::from_millis(500)
            }
        }
    }
}

#[derive(Clone, Debug)]
pub struct Toast {
    pub text: String,
    pub kind: ToastKind,
    pub born: Instant,
}

#[derive(Clone, Copy, Default, Debug)]
pub struct Glide {
    pub key: u64,
    pub pos: f32,
}

impl Glide {
    pub fn toward(&mut self, key: u64, target: f32) -> bool {
        if self.key != key {
            *self = Glide { key, pos: target };
            return false;
        }
        self.pos += (target - self.pos) * 0.45;
        if (self.pos - target).abs() < 0.05 {
            self.pos = target;
            return false;
        }
        true
    }
}

#[derive(Clone, Debug)]
pub enum Modal {
    Help {
        opened: Instant,
    },
    ThemePicker {
        sel: usize,
        prev: usize,
        opened: Instant,
    },
}

#[derive(Clone, Debug)]
pub enum Click {
    Kind(KindFilter),
    SidebarRow(usize),
    SearchBar,
    ArticlePane,
    ArticleLink(String),
    InspectorTab(InspectorTab),
    InspectorRow(usize),
    ThemeRow(usize),
    ModalBackdrop,
    ModalInner,
}

#[derive(Clone, Debug, Default)]
pub struct History {
    entries: Vec<String>,
    cursor: Option<usize>,
}

impl History {
    pub fn push(&mut self, slug: String) {
        if let Some(cur) = self.cursor {
            if self.entries.get(cur).map(String::as_str) == Some(slug.as_str()) {
                return;
            }
            self.entries.truncate(cur + 1);
        }
        self.entries.push(slug);
        self.cursor = Some(self.entries.len() - 1);
    }

    pub fn back(&mut self) -> Option<&str> {
        let cur = self.cursor?;
        if cur == 0 {
            return None;
        }
        self.cursor = Some(cur - 1);
        self.entries.get(cur - 1).map(String::as_str)
    }

    pub fn forward(&mut self) -> Option<&str> {
        let cur = self.cursor?;
        if cur + 1 >= self.entries.len() {
            return None;
        }
        self.cursor = Some(cur + 1);
        self.entries.get(cur + 1).map(String::as_str)
    }

    pub fn can_back(&self) -> bool {
        self.cursor.is_some_and(|c| c > 0)
    }

    pub fn can_forward(&self) -> bool {
        self.cursor.is_some_and(|c| c + 1 < self.entries.len())
    }

    pub fn position(&self) -> (usize, usize) {
        match self.cursor {
            Some(c) => (c + 1, self.entries.len()),
            None => (0, 0),
        }
    }
}

pub struct App {
    pub store: WikiStore,
    pub wiki_home: PathBuf,
    pub show_gated: bool,
    pub kind: KindFilter,
    pub query: String,
    pub searching: bool,
    pub filtered: Vec<usize>,
    pub sidebar_sel: usize,
    pub sidebar_off: usize,
    pub sidebar_open: bool,

    pub current_slug: Option<String>,
    pub article_scroll: usize,
    pub article_viewport_h: usize,
    pub article_cache_key: (String, u16, usize, bool),
    pub article_cache: RenderedArticle,

    pub inspector_open: bool,
    pub inspector_tab: InspectorTab,
    pub inspector_sel: usize,
    pub inspector_off: usize,

    pub focus: Focus,
    pub history: History,

    pub theme_idx: usize,
    pub modal: Option<Modal>,
    pub toasts: Vec<Toast>,
    pub sidebar_glide: Glide,
    pub inspector_glide: Glide,
    pub modal_glide: Glide,

    pub hits: Vec<(Rect, Click)>,
    pub sidebar_rect: Rect,
    pub article_rect: Rect,
    pub inspector_rect: Rect,

    pub started: Instant,
    pub dirty: bool,
    pub next_frame: Option<Instant>,
    pub should_quit: bool,
    pub pending_g: bool,
}

impl App {
    pub fn new(
        wiki_home: PathBuf,
        initial_page: Option<String>,
        show_gated: bool,
        theme_name: Option<String>,
    ) -> Self {
        let store = WikiStore::load(&wiki_home);
        let theme_idx = theme_name.as_deref().and_then(find_theme).unwrap_or(0);

        let mut app = Self {
            store,
            wiki_home,
            show_gated,
            kind: KindFilter::All,
            query: String::new(),
            searching: false,
            filtered: Vec::new(),
            sidebar_sel: 0,
            sidebar_off: 0,
            sidebar_open: true,
            current_slug: None,
            article_scroll: 0,
            article_viewport_h: 24,
            article_cache_key: (String::new(), 0, usize::MAX, false),
            article_cache: RenderedArticle::default(),
            inspector_open: true,
            inspector_tab: InspectorTab::Links,
            inspector_sel: 0,
            inspector_off: 0,
            focus: Focus::Sidebar,
            history: History::default(),
            theme_idx,
            modal: None,
            toasts: Vec::new(),
            sidebar_glide: Glide::default(),
            inspector_glide: Glide::default(),
            modal_glide: Glide::default(),
            hits: Vec::new(),
            sidebar_rect: Rect::default(),
            article_rect: Rect::default(),
            inspector_rect: Rect::default(),
            started: Instant::now(),
            dirty: true,
            next_frame: None,
            should_quit: false,
            pending_g: false,
        };

        app.refresh_filter();

        if let Some(slug) = initial_page {
            if !app.open_slug(&slug, true) {
                app.warn(format!("Page not found: {slug}"));
                app.open_selected_sidebar(true);
            } else {
                app.focus = Focus::Article;
            }
        } else {
            app.open_selected_sidebar(true);
        }

        app
    }

    pub fn pal(&self) -> Palette {
        THEMES[self.theme_idx % THEMES.len()].palette
    }

    pub fn current_page(&self) -> Option<&WikiPage> {
        self.current_slug
            .as_deref()
            .and_then(|s| self.store.get(s))
            .filter(|p| self.show_gated || !p.is_gated())
    }

    pub fn animate(&mut self, after: Duration) {
        let at = Instant::now() + after;
        self.next_frame = Some(match self.next_frame {
            Some(prev) => prev.min(at),
            None => at,
        });
    }

    pub fn push_toast(&mut self, kind: ToastKind, text: impl Into<String>) {
        let text = text.into();
        self.toasts.retain(|t| t.text != text);
        self.toasts.push(Toast {
            text,
            kind,
            born: Instant::now(),
        });
        if self.toasts.len() > 4 {
            let excess = self.toasts.len() - 4;
            self.toasts.drain(0..excess);
        }
        self.dirty = true;
    }

    pub fn ok(&mut self, msg: impl Into<String>) {
        self.push_toast(ToastKind::Success, msg);
    }

    pub fn info(&mut self, msg: impl Into<String>) {
        self.push_toast(ToastKind::Info, msg);
    }

    pub fn warn(&mut self, msg: impl Into<String>) {
        self.push_toast(ToastKind::Warning, msg);
    }

    pub fn err(&mut self, msg: impl Into<String>) {
        self.push_toast(ToastKind::Error, msg);
    }

    pub fn expire_toasts(&mut self) -> bool {
        let before = self.toasts.len();
        self.toasts.retain(|t| t.born.elapsed() < t.kind.lifetime());
        self.toasts.len() != before
    }

    pub fn refresh_filter(&mut self) {
        let prev_slug = self
            .filtered
            .get(self.sidebar_sel)
            .and_then(|&idx| self.store.pages.get(idx))
            .map(|p| p.slug.clone());

        self.filtered = self.store.filter(self.kind, self.show_gated, &self.query);

        if let Some(slug) = prev_slug
            && let Some(pos) = self
                .filtered
                .iter()
                .position(|&idx| self.store.pages[idx].slug == slug)
        {
            self.sidebar_sel = pos;
        } else if self.sidebar_sel >= self.filtered.len() {
            self.sidebar_sel = self.filtered.len().saturating_sub(1);
        }
        self.dirty = true;
    }

    pub fn open_slug(&mut self, slug: &str, record_history: bool) -> bool {
        let Some(page) = self.store.get(slug) else {
            return false;
        };
        if page.is_gated() && !self.show_gated {
            return false;
        }
        self.current_slug = Some(slug.to_string());
        self.article_scroll = 0;
        self.inspector_sel = 0;
        self.inspector_off = 0;
        if record_history {
            self.history.push(slug.to_string());
        }
        // Sync sidebar selection if slug is currently in filtered list
        if let Some(pos) = self
            .filtered
            .iter()
            .position(|&idx| self.store.pages[idx].slug == slug)
        {
            self.sidebar_sel = pos;
        }
        self.dirty = true;
        true
    }

    pub fn open_selected_sidebar(&mut self, record_history: bool) {
        if let Some(&idx) = self.filtered.get(self.sidebar_sel) {
            let slug = self.store.pages[idx].slug.clone();
            self.open_slug(&slug, record_history);
        }
    }

    pub fn ensure_rendered(&mut self, inner_width: u16) {
        let slug = self.current_slug.clone().unwrap_or_default();
        let key = (slug.clone(), inner_width, self.theme_idx, self.show_gated);
        if self.article_cache_key == key {
            return;
        }
        let pal = self.pal();
        self.article_cache = match self.current_page() {
            Some(page) => render_article(page, &self.store, self.show_gated, inner_width, &pal),
            None => RenderedArticle::default(),
        };
        self.article_cache_key = key;
    }

    pub fn reload(&mut self) {
        self.store = WikiStore::load(&self.wiki_home);
        self.article_cache_key.1 = 0; // force re-render
        self.refresh_filter();
        if self.current_slug.is_some() && self.current_page().is_none() {
            self.current_slug = None;
            self.open_selected_sidebar(false);
        }
        if self.store.total_pages == 0 && self.store.total_inbox == 0 {
            self.err(format!("No pages found in {}", self.wiki_home.display()));
        } else {
            self.ok(format!(
                "Reloaded {} pages, {} inbox",
                self.store.total_pages, self.store.total_inbox
            ));
        }
    }

    pub fn inspector_len(&self) -> usize {
        let Some(slug) = self.current_slug.as_deref() else {
            return 0;
        };
        match self.inspector_tab {
            InspectorTab::Links => self.store.visible_links(slug, self.show_gated).len(),
            InspectorTab::Backlinks => self.store.visible_backlinks(slug, self.show_gated).len(),
            InspectorTab::Outline => self.store.get(slug).map(|p| p.headings.len()).unwrap_or(0),
        }
    }

    fn activate_inspector_item(&mut self) {
        let Some(slug) = self.current_slug.clone() else {
            return;
        };
        match self.inspector_tab {
            InspectorTab::Links => {
                let links = self.store.visible_links(&slug, self.show_gated);
                if let Some((target, exists)) = links.get(self.inspector_sel) {
                    if *exists {
                        self.open_slug(target, true);
                        self.focus = Focus::Article;
                    } else {
                        self.warn(format!("Page [[{target}]] does not exist yet"));
                    }
                }
            }
            InspectorTab::Backlinks => {
                let backs = self.store.visible_backlinks(&slug, self.show_gated);
                if let Some(target) = backs.get(self.inspector_sel) {
                    self.open_slug(target, true);
                    self.focus = Focus::Article;
                }
            }
            InspectorTab::Outline => {
                if let Some(&line) = self.article_cache.heading_lines.get(self.inspector_sel) {
                    self.article_scroll = line;
                    self.focus = Focus::Article;
                }
            }
        }
    }

    pub fn go_back(&mut self) {
        if let Some(slug) = self.history.back().map(str::to_string) {
            self.open_slug(&slug, false);
        } else {
            self.info("At start of history");
        }
    }

    pub fn go_forward(&mut self) {
        if let Some(slug) = self.history.forward().map(str::to_string) {
            self.open_slug(&slug, false);
        } else {
            self.info("At end of history");
        }
    }

    pub fn toggle_gated(&mut self) {
        self.show_gated = !self.show_gated;
        self.article_cache_key.1 = 0;
        self.refresh_filter();
        if self.current_slug.is_some() && self.current_page().is_none() {
            self.current_slug = None;
            self.open_selected_sidebar(false);
        }
        if self.show_gated {
            self.warn(format!(
                "Showing gated pages ({} total)",
                self.store.total_gated
            ));
        } else {
            self.info("Gated pages hidden");
        }
    }

    fn cycle_focus(&mut self, forward: bool) {
        let mut order = Vec::with_capacity(3);
        if self.sidebar_open {
            order.push(Focus::Sidebar);
        }
        order.push(Focus::Article);
        if self.inspector_open {
            order.push(Focus::Inspector);
        }
        let pos = order.iter().position(|&f| f == self.focus).unwrap_or(0);
        let next = if forward {
            (pos + 1) % order.len()
        } else {
            (pos + order.len() - 1) % order.len()
        };
        self.focus = order[next];
    }

    fn clamp_article_scroll(&mut self) {
        let max_scroll = self
            .article_cache
            .lines
            .len()
            .saturating_sub(self.article_viewport_h.max(1));
        if self.article_scroll > max_scroll {
            self.article_scroll = max_scroll;
        }
    }

    pub fn on_key(&mut self, key: KeyEvent) {
        self.dirty = true;

        // Ctrl+C always quits
        if key.modifiers.contains(KeyModifiers::CONTROL) && key.code == KeyCode::Char('c') {
            self.should_quit = true;
            return;
        }

        // Modal takes all keys first
        if self.modal.is_some() {
            self.on_modal_key(key);
            return;
        }

        // Search input mode
        if self.searching {
            self.on_search_key(key);
            return;
        }

        // `gg` sequence
        if self.pending_g {
            self.pending_g = false;
            if key.code == KeyCode::Char('g') {
                match self.focus {
                    Focus::Sidebar => {
                        self.sidebar_sel = 0;
                        self.open_selected_sidebar(false);
                    }
                    Focus::Article => self.article_scroll = 0,
                    Focus::Inspector => self.inspector_sel = 0,
                }
                return;
            } else {
                // Single 'g' was pressed followed by another key — toggle gated was intended if they pressed g?
                // No, 'g' toggles gated directly (requested by spec); use Home/End and Shift-G for top/bottom!
            }
        }

        // Global shortcuts
        match key.code {
            KeyCode::Char('q') => {
                self.should_quit = true;
                return;
            }
            KeyCode::Char('?') => {
                self.modal = Some(Modal::Help {
                    opened: Instant::now(),
                });
                return;
            }
            KeyCode::F(2) | KeyCode::Char('t') => {
                self.modal = Some(Modal::ThemePicker {
                    sel: self.theme_idx,
                    prev: self.theme_idx,
                    opened: Instant::now(),
                });
                return;
            }
            KeyCode::Char('/') => {
                self.sidebar_open = true;
                self.focus = Focus::Sidebar;
                self.searching = true;
                return;
            }
            KeyCode::Esc => {
                if !self.query.is_empty() {
                    self.query.clear();
                    self.refresh_filter();
                    self.info("Search cleared");
                }
                return;
            }
            KeyCode::Char('s') => {
                self.sidebar_open = !self.sidebar_open;
                if !self.sidebar_open && self.focus == Focus::Sidebar {
                    self.focus = Focus::Article;
                }
                return;
            }
            KeyCode::Char('b') => {
                if self.inspector_open
                    && self.inspector_tab == InspectorTab::Backlinks
                    && self.focus == Focus::Inspector
                {
                    self.inspector_open = false;
                    self.focus = Focus::Article;
                } else {
                    self.inspector_open = true;
                    self.inspector_tab = InspectorTab::Backlinks;
                    self.inspector_sel = 0;
                    self.inspector_off = 0;
                    self.focus = Focus::Inspector;
                }
                return;
            }
            KeyCode::Char('o') => {
                if self.inspector_open
                    && self.inspector_tab == InspectorTab::Outline
                    && self.focus == Focus::Inspector
                {
                    self.inspector_open = false;
                    self.focus = Focus::Article;
                } else {
                    self.inspector_open = true;
                    self.inspector_tab = InspectorTab::Outline;
                    self.inspector_sel = 0;
                    self.inspector_off = 0;
                    self.focus = Focus::Inspector;
                }
                return;
            }
            KeyCode::Char('g') => {
                self.toggle_gated();
                return;
            }
            KeyCode::Char('r') => {
                self.reload();
                return;
            }
            KeyCode::Backspace | KeyCode::Char('[') => {
                self.go_back();
                return;
            }
            KeyCode::Char(']') => {
                self.go_forward();
                return;
            }
            KeyCode::Tab => {
                self.cycle_focus(true);
                return;
            }
            KeyCode::BackTab => {
                self.cycle_focus(false);
                return;
            }
            // Quick kind filter keys 1..=8
            KeyCode::Char(c @ '1'..='8') => {
                let idx = (c as usize) - ('1' as usize);
                if let Some(&k) = KindFilter::ALL.get(idx) {
                    self.kind = k;
                    self.sidebar_open = true;
                    self.refresh_filter();
                    self.open_selected_sidebar(false);
                }
                return;
            }
            _ => {}
        }

        // Ctrl-d / Ctrl-u fast scroll
        if key.modifiers.contains(KeyModifiers::CONTROL) {
            match key.code {
                KeyCode::Char('d') => {
                    self.page_scroll(true);
                    return;
                }
                KeyCode::Char('u') => {
                    self.page_scroll(false);
                    return;
                }
                _ => {}
            }
        }

        // Focus-specific keys
        match self.focus {
            Focus::Sidebar => self.on_sidebar_key(key),
            Focus::Article => self.on_article_key(key),
            Focus::Inspector => self.on_inspector_key(key),
        }
    }

    fn on_modal_key(&mut self, key: KeyEvent) {
        let Some(modal) = self.modal.take() else {
            return;
        };
        match modal {
            Modal::Help { .. } => {
                if !matches!(
                    key.code,
                    KeyCode::Esc | KeyCode::Char('?') | KeyCode::Char('q') | KeyCode::Enter
                ) {
                    self.modal = Some(modal);
                }
            }
            Modal::ThemePicker {
                mut sel,
                prev,
                opened,
            } => match key.code {
                KeyCode::Esc | KeyCode::Char('q') => {
                    self.theme_idx = prev;
                    self.article_cache_key.1 = 0;
                }
                KeyCode::Enter => {
                    self.theme_idx = sel;
                    self.article_cache_key.1 = 0;
                    self.ok(format!("Theme: {}", THEMES[sel].label));
                }
                KeyCode::Down | KeyCode::Char('j') => {
                    sel = (sel + 1) % THEMES.len();
                    self.theme_idx = sel;
                    self.article_cache_key.1 = 0;
                    self.modal = Some(Modal::ThemePicker { sel, prev, opened });
                }
                KeyCode::Up | KeyCode::Char('k') => {
                    sel = (sel + THEMES.len() - 1) % THEMES.len();
                    self.theme_idx = sel;
                    self.article_cache_key.1 = 0;
                    self.modal = Some(Modal::ThemePicker { sel, prev, opened });
                }
                _ => {
                    self.modal = Some(Modal::ThemePicker { sel, prev, opened });
                }
            },
        }
    }

    fn on_search_key(&mut self, key: KeyEvent) {
        match key.code {
            KeyCode::Esc => {
                self.searching = false;
                if !self.query.is_empty() {
                    self.query.clear();
                    self.refresh_filter();
                }
            }
            KeyCode::Enter => {
                self.searching = false;
                self.open_selected_sidebar(true);
                self.focus = Focus::Article;
            }
            KeyCode::Backspace => {
                self.query.pop();
                self.sidebar_sel = 0;
                self.sidebar_off = 0;
                self.filtered = self.store.filter(self.kind, self.show_gated, &self.query);
                self.open_selected_sidebar(false);
            }
            KeyCode::Down => {
                if self.sidebar_sel + 1 < self.filtered.len() {
                    self.sidebar_sel += 1;
                    self.open_selected_sidebar(false);
                }
            }
            KeyCode::Up => {
                if self.sidebar_sel > 0 {
                    self.sidebar_sel -= 1;
                    self.open_selected_sidebar(false);
                }
            }
            KeyCode::Char(c) if !key.modifiers.contains(KeyModifiers::CONTROL) => {
                self.query.push(c);
                self.sidebar_sel = 0;
                self.sidebar_off = 0;
                self.filtered = self.store.filter(self.kind, self.show_gated, &self.query);
                self.open_selected_sidebar(false);
            }
            _ => {}
        }
    }

    fn on_sidebar_key(&mut self, key: KeyEvent) {
        match key.code {
            KeyCode::Down | KeyCode::Char('j') => {
                if self.sidebar_sel + 1 < self.filtered.len() {
                    self.sidebar_sel += 1;
                    self.open_selected_sidebar(false);
                }
            }
            KeyCode::Up | KeyCode::Char('k') => {
                if self.sidebar_sel > 0 {
                    self.sidebar_sel -= 1;
                    self.open_selected_sidebar(false);
                }
            }
            KeyCode::PageDown => self.page_scroll(true),
            KeyCode::PageUp => self.page_scroll(false),
            KeyCode::Home => {
                self.sidebar_sel = 0;
                self.open_selected_sidebar(false);
            }
            KeyCode::End | KeyCode::Char('G') => {
                self.sidebar_sel = self.filtered.len().saturating_sub(1);
                self.open_selected_sidebar(false);
            }
            KeyCode::Left | KeyCode::Char('h') => {
                self.kind = self.kind.prev();
                self.refresh_filter();
                self.open_selected_sidebar(false);
            }
            KeyCode::Right | KeyCode::Char('l') => {
                self.kind = self.kind.next();
                self.refresh_filter();
                self.open_selected_sidebar(false);
            }
            KeyCode::Enter => {
                self.open_selected_sidebar(true);
                self.focus = Focus::Article;
            }
            _ => {}
        }
    }

    fn on_article_key(&mut self, key: KeyEvent) {
        match key.code {
            KeyCode::Down | KeyCode::Char('j') => {
                self.article_scroll = self.article_scroll.saturating_add(1);
                self.clamp_article_scroll();
            }
            KeyCode::Up | KeyCode::Char('k') => {
                self.article_scroll = self.article_scroll.saturating_sub(1);
            }
            KeyCode::PageDown | KeyCode::Char(' ') => self.page_scroll(true),
            KeyCode::PageUp => self.page_scroll(false),
            KeyCode::Home => self.article_scroll = 0,
            KeyCode::End | KeyCode::Char('G') => {
                self.article_scroll = usize::MAX;
                self.clamp_article_scroll();
            }
            _ => {}
        }
    }

    fn on_inspector_key(&mut self, key: KeyEvent) {
        let len = self.inspector_len();
        match key.code {
            KeyCode::Down | KeyCode::Char('j') => {
                if self.inspector_sel + 1 < len {
                    self.inspector_sel += 1;
                }
            }
            KeyCode::Up | KeyCode::Char('k') => {
                if self.inspector_sel > 0 {
                    self.inspector_sel -= 1;
                }
            }
            KeyCode::PageDown => self.page_scroll(true),
            KeyCode::PageUp => self.page_scroll(false),
            KeyCode::Home => self.inspector_sel = 0,
            KeyCode::End | KeyCode::Char('G') => {
                self.inspector_sel = len.saturating_sub(1);
            }
            KeyCode::Left | KeyCode::Char('h') => {
                self.inspector_tab = self.inspector_tab.prev();
                self.inspector_sel = 0;
                self.inspector_off = 0;
            }
            KeyCode::Right | KeyCode::Char('l') => {
                self.inspector_tab = self.inspector_tab.next();
                self.inspector_sel = 0;
                self.inspector_off = 0;
            }
            KeyCode::Enter => self.activate_inspector_item(),
            _ => {}
        }
    }

    fn page_scroll(&mut self, down: bool) {
        let step = (self.article_viewport_h / 2).max(6);
        match self.focus {
            Focus::Sidebar => {
                if down {
                    self.sidebar_sel =
                        (self.sidebar_sel + step).min(self.filtered.len().saturating_sub(1));
                } else {
                    self.sidebar_sel = self.sidebar_sel.saturating_sub(step);
                }
                self.open_selected_sidebar(false);
            }
            Focus::Article => {
                if down {
                    self.article_scroll = self.article_scroll.saturating_add(step);
                    self.clamp_article_scroll();
                } else {
                    self.article_scroll = self.article_scroll.saturating_sub(step);
                }
            }
            Focus::Inspector => {
                let len = self.inspector_len();
                if down {
                    self.inspector_sel = (self.inspector_sel + step).min(len.saturating_sub(1));
                } else {
                    self.inspector_sel = self.inspector_sel.saturating_sub(step);
                }
            }
        }
    }

    pub fn on_mouse(&mut self, ev: MouseEvent) {
        match ev.kind {
            MouseEventKind::ScrollDown => {
                self.dirty = true;
                let pt = (ev.column, ev.row);
                if contains(self.sidebar_rect, pt) {
                    self.sidebar_sel =
                        (self.sidebar_sel + 3).min(self.filtered.len().saturating_sub(1));
                    self.open_selected_sidebar(false);
                } else if contains(self.inspector_rect, pt) {
                    let len = self.inspector_len();
                    self.inspector_sel = (self.inspector_sel + 2).min(len.saturating_sub(1));
                } else {
                    self.article_scroll = self.article_scroll.saturating_add(3);
                    self.clamp_article_scroll();
                }
            }
            MouseEventKind::ScrollUp => {
                self.dirty = true;
                let pt = (ev.column, ev.row);
                if contains(self.sidebar_rect, pt) {
                    self.sidebar_sel = self.sidebar_sel.saturating_sub(3);
                    self.open_selected_sidebar(false);
                } else if contains(self.inspector_rect, pt) {
                    self.inspector_sel = self.inspector_sel.saturating_sub(2);
                } else {
                    self.article_scroll = self.article_scroll.saturating_sub(3);
                }
            }
            MouseEventKind::Down(MouseButton::Left) => {
                self.dirty = true;
                let pt = (ev.column, ev.row);
                // Take the last matching hit so overlays/links win over underlying panes
                let hit = self
                    .hits
                    .iter()
                    .rev()
                    .find(|(r, _)| contains(*r, pt))
                    .map(|(_, c)| c.clone());
                if let Some(click) = hit {
                    self.handle_click(click);
                }
            }
            _ => {}
        }
    }

    fn handle_click(&mut self, click: Click) {
        match click {
            Click::ModalBackdrop => {
                if let Some(Modal::ThemePicker { prev, .. }) = self.modal.take() {
                    self.theme_idx = prev;
                    self.article_cache_key.1 = 0;
                }
            }
            Click::ModalInner => {}
            Click::ThemeRow(idx) => {
                if idx < THEMES.len() {
                    self.theme_idx = idx;
                    self.article_cache_key.1 = 0;
                    self.modal = None;
                    self.ok(format!("Theme: {}", THEMES[idx].label));
                }
            }
            Click::Kind(k) => {
                self.searching = false;
                self.kind = k;
                self.focus = Focus::Sidebar;
                self.refresh_filter();
                self.open_selected_sidebar(false);
            }
            Click::SearchBar => {
                self.focus = Focus::Sidebar;
                self.searching = true;
            }
            Click::SidebarRow(idx) => {
                self.searching = false;
                self.focus = Focus::Sidebar;
                if idx < self.filtered.len() {
                    self.sidebar_sel = idx;
                    self.open_selected_sidebar(true);
                }
            }
            Click::ArticlePane => {
                self.searching = false;
                self.focus = Focus::Article;
            }
            Click::ArticleLink(target) => {
                self.searching = false;
                self.focus = Focus::Article;
                if !self.open_slug(&target, true) {
                    self.warn(format!("Page [[{target}]] not found"));
                }
            }
            Click::InspectorTab(tab) => {
                self.searching = false;
                self.focus = Focus::Inspector;
                self.inspector_tab = tab;
                self.inspector_sel = 0;
                self.inspector_off = 0;
            }
            Click::InspectorRow(idx) => {
                self.searching = false;
                self.focus = Focus::Inspector;
                self.inspector_sel = idx;
                self.activate_inspector_item();
            }
        }
    }
}

fn contains(r: Rect, (x, y): (u16, u16)) -> bool {
    x >= r.x && x < r.x.saturating_add(r.width) && y >= r.y && y < r.y.saturating_add(r.height)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn reload_closes_a_newly_gated_article() {
        let root = std::env::temp_dir().join(format!("wiki-tui-reload-{}", std::process::id()));
        let pages = root.join("pages");
        std::fs::create_dir_all(&pages).unwrap();
        let path = pages.join("sample.md");
        std::fs::write(&path, "---\ntitle: Open\n---\nPublic body").unwrap();
        let mut app = App::new(root.clone(), Some("sample".into()), false, None);
        app.ensure_rendered(80);
        assert!(!app.article_cache.lines.is_empty());

        std::fs::write(&path, "---\ngated: Only when asked\n---\nPrivate body").unwrap();
        app.reload();
        app.ensure_rendered(80);
        std::fs::remove_dir_all(&root).unwrap();
        assert!(app.current_page().is_none());
        assert!(app.article_cache.lines.is_empty());
    }

    #[test]
    fn history_back_forward_and_branch_truncate() {
        let mut h = History::default();
        assert!(!h.can_back());
        assert!(!h.can_forward());

        h.push("a".into());
        h.push("b".into());
        h.push("b".into()); // duplicate ignored
        h.push("c".into());
        assert_eq!(h.position(), (3, 3));

        assert_eq!(h.back(), Some("b"));
        assert_eq!(h.back(), Some("a"));
        assert_eq!(h.back(), None);
        assert_eq!(h.forward(), Some("b"));

        // Branching truncates "c"
        h.push("d".into());
        assert!(!h.can_forward());
        assert_eq!(h.position(), (3, 3));
        assert_eq!(h.back(), Some("b"));
        assert_eq!(h.forward(), Some("d"));
    }
}
