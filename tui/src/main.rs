//! `wiki-tui` — Wikipedia-style Ratatui TUI for browsing a wiki-memory store.

mod app;
mod markdown;
mod theme;
mod ui;
mod wiki;

use app::App;
use crossterm::cursor::Show;
use crossterm::event::{self, DisableMouseCapture, EnableMouseCapture, Event};
use crossterm::execute;
use crossterm::terminal::{
    EnterAlternateScreen, LeaveAlternateScreen, disable_raw_mode, enable_raw_mode,
};
use ratatui::Terminal;
use ratatui::backend::CrosstermBackend;
use std::io;
use std::path::PathBuf;
use std::time::{Duration, Instant};

struct Args {
    wiki_home: PathBuf,
    page: Option<String>,
    gated: bool,
    theme: Option<String>,
}

const USAGE: &str = "\
wiki-tui — Wikipedia-style TUI for wiki-memory

Usage:
  wiki-tui [--wiki-home PATH] [--page SLUG] [--gated] [--theme NAME]

Options:
  --wiki-home PATH   Path to the wiki directory (default: WIKI_HOME, from the environment or
                     ~/.config/wiki-memory/env, else ~/.local/share/wiki-memory/wiki)
  --page SLUG        Jump straight to SLUG on launch
  --gated            Include gated pages on launch (default: hidden; press 'g' to toggle)
  --theme NAME       Initial colour theme (press 't' or F2 in-app to pick)
  -h, --help         Show this help
";

fn parse_args() -> Result<Option<Args>, String> {
    let mut wiki_home = wiki::default_wiki_home();
    let mut page = None;
    let mut gated = false;
    let mut theme = wiki::setting("WIKI_TUI_THEME");

    let mut it = std::env::args().skip(1);
    while let Some(arg) = it.next() {
        match arg.as_str() {
            "-h" | "--help" => {
                print!("{USAGE}");
                return Ok(None);
            }
            "--gated" => gated = true,
            "--wiki-home" => {
                let v = it.next().ok_or("--wiki-home requires a path")?;
                wiki_home = PathBuf::from(v);
            }
            "--page" => {
                let v = it.next().ok_or("--page requires a slug")?;
                page = Some(v);
            }
            "--theme" => {
                let v = it.next().ok_or("--theme requires a theme name")?;
                theme = Some(v);
            }
            s if s.starts_with("--wiki-home=") => {
                wiki_home = PathBuf::from(&s["--wiki-home=".len()..]);
            }
            s if s.starts_with("--page=") => {
                page = Some(s["--page=".len()..].to_string());
            }
            s if s.starts_with("--theme=") => {
                theme = Some(s["--theme=".len()..].to_string());
            }
            other => return Err(format!("unknown argument: {other}\n\n{USAGE}")),
        }
    }

    Ok(Some(Args {
        wiki_home,
        page,
        gated,
        theme,
    }))
}

fn main() {
    let args = match parse_args() {
        Ok(Some(a)) => a,
        Ok(None) => return,
        Err(e) => {
            eprintln!("error: {e}");
            std::process::exit(2);
        }
    };

    if let Err(e) = run(args) {
        eprintln!("wiki-tui error: {e}");
        std::process::exit(1);
    }
}

struct TerminalRestore;

impl Drop for TerminalRestore {
    fn drop(&mut self) {
        let _ = disable_raw_mode();
        let mut stdout = io::stdout();
        let _ = execute!(stdout, DisableMouseCapture);
        let _ = execute!(stdout, LeaveAlternateScreen, Show);
    }
}

fn run(args: Args) -> io::Result<()> {
    let mut app = App::new(args.wiki_home, args.page, args.gated, args.theme);

    enable_raw_mode()?;
    let _restore = TerminalRestore;
    let mut stdout = io::stdout();
    execute!(stdout, EnterAlternateScreen, EnableMouseCapture)?;
    let backend = CrosstermBackend::new(stdout);
    let mut terminal = Terminal::new(backend)?;
    terminal.clear()?;

    event_loop(&mut terminal, &mut app)
}

fn event_loop(
    terminal: &mut Terminal<CrosstermBackend<io::Stdout>>,
    app: &mut App,
) -> io::Result<()> {
    const FRAME: Duration = Duration::from_millis(16);
    let mut last_draw = Instant::now() - FRAME;

    while !app.should_quit {
        if app.expire_toasts() {
            app.dirty = true;
        }
        if app.next_frame.is_some_and(|t| Instant::now() >= t) {
            app.next_frame = None;
            app.dirty = true;
        }
        if app.dirty && last_draw.elapsed() >= FRAME {
            app.dirty = false;
            last_draw = Instant::now();
            terminal.draw(|f| ui::draw(f, app))?;
        }

        let now = Instant::now();
        let mut wake = now + Duration::from_millis(40);
        if app.dirty {
            wake = wake.min(last_draw + FRAME);
        }
        if let Some(t) = app.next_frame {
            wake = wake.min(t);
        }

        if event::poll(wake.saturating_duration_since(now))? {
            handle_event(event::read()?, app);
            while !app.should_quit && event::poll(Duration::ZERO)? {
                handle_event(event::read()?, app);
            }
        }
    }

    Ok(())
}

fn handle_event(ev: Event, app: &mut App) {
    match ev {
        Event::Key(k) => app.on_key(k),
        Event::Mouse(m) => app.on_mouse(m),
        Event::Resize(_, _) => app.dirty = true,
        _ => {}
    }
}
