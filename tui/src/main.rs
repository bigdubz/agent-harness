//! chatui — a codex-style TUI for agent-harness.
//!
//! Spawns `localhost.py --json-events` as a child process and renders its
//! event stream: streaming transcript with collapsible thinking/tool-call
//! sections, a composer, confirm/ask prompts, and a status footer.

mod app;
mod backend;
mod markdown;
mod render;
mod wrap;

use std::io;
use std::time::Duration;

use app::App;
use backend::Backend;
use crossterm::event::{
    self, DisableBracketedPaste, DisableMouseCapture, EnableBracketedPaste, EnableMouseCapture,
    Event as CtEvent, KeyCode, KeyEvent, KeyEventKind, KeyModifiers, KeyboardEnhancementFlags,
    MouseEvent, MouseEventKind, PopKeyboardEnhancementFlags, PushKeyboardEnhancementFlags,
};
use crossterm::execute;
use crossterm::terminal::supports_keyboard_enhancement;

const TICK: Duration = Duration::from_millis(150);

fn main() -> io::Result<()> {
    let args: Vec<String> = std::env::args().skip(1).collect();
    let backend = Backend::spawn(&args)?;

    let mut terminal = ratatui::init();
    // kitty keyboard protocol (disambiguated codes, shift+enter newline);
    // conhost's legacy API doesn't implement it — only windows terminal
    // and most unix terminals do
    let kitty = supports_keyboard_enhancement().unwrap_or(false);
    if kitty {
        execute!(
            terminal.backend_mut(),
            PushKeyboardEnhancementFlags(KeyboardEnhancementFlags::DISAMBIGUATE_ESCAPE_CODES)
        )?;
    }
    execute!(
        terminal.backend_mut(),
        EnableMouseCapture,
        EnableBracketedPaste
    )?;

    if std::env::var("CHATUI_DEBUG").is_ok() {
        eprintln!("[chatui] terminal size: {:?}", crossterm::terminal::size());
    }
    let result = run(&mut terminal, backend);

    execute!(
        terminal.backend_mut(),
        DisableMouseCapture,
        DisableBracketedPaste
    )?;
    if kitty {
        execute!(terminal.backend_mut(), PopKeyboardEnhancementFlags)?;
    }
    ratatui::restore();
    result
}

fn run(terminal: &mut ratatui::DefaultTerminal, backend: Backend) -> io::Result<()> {
    let mut app = App::new(backend);
    loop {
        terminal.draw(|f| render::draw(&mut app, f))?;

        if event::poll(TICK)? {
            match event::read()? {
                CtEvent::Key(k) => handle_key(&mut app, k),
                CtEvent::Mouse(m) => handle_mouse(&mut app, m),
                CtEvent::Paste(s) => {
                    if !app.focus_transcript {
                        app.insert_str(&s);
                    }
                }
                CtEvent::Resize(..) => {}
                _ => {}
            }
        }
        while let Ok(ev) = app.backend.rx.try_recv() {
            app.apply(ev);
        }
        app.tick = app.tick.wrapping_add(1);
        if app.done || (app.quit_sent && app.backend.exited()) {
            break;
        }
    }
    Ok(())
}

fn handle_key(app: &mut App, key: KeyEvent) {
    if key.kind == KeyEventKind::Release {
        return;
    }
    let ctrl = key.modifiers.contains(KeyModifiers::CONTROL);
    let shift = key.modifiers.contains(KeyModifiers::SHIFT);

    // global
    match key.code {
        KeyCode::Char('c') if ctrl => return app.request_quit(),
        KeyCode::Char('s') if ctrl && app.temporary => return app.request_save(),
        KeyCode::Char('g') if ctrl => return app.newline(),
        KeyCode::Tab => {
            // contextual: cycle the slash palette when it's open,
            // otherwise toggle transcript/composer focus
            app.slash_sync();
            if app.slash_open() {
                app.slash_cycle();
            } else {
                app.toggle_focus();
            }
            return;
        }
        KeyCode::Esc => {
            if app.busy {
                app.interrupt();
            } else {
                app.slash_sync();
                if app.slash_open() {
                    app.slash_dismissed = true;
                } else if app.mode != app::ComposerMode::Chat {
                    app.submit(); // empty confirm/answer
                }
            }
            return;
        }
        _ => {}
    }

    if app.focus_transcript {
        transcript_key(app, key);
    } else {
        composer_key(app, key, shift);
    }
}

fn transcript_key(app: &mut App, key: KeyEvent) {
    match key.code {
        // vim-style: k/j move between toggleable items (thinking/tools)
        KeyCode::Char('k') => app.select_prev(),
        KeyCode::Char('j') => app.select_next(),
        KeyCode::Enter => app.toggle_selected(),
        KeyCode::PageUp => app.scroll_by(-(app.view_h.max(1) as isize - 1)),
        KeyCode::PageDown => app.scroll_by(app.view_h.max(1) as isize - 1),
        KeyCode::Home => app.scroll_to(true),
        KeyCode::End => app.scroll_to(false),
        KeyCode::Char('+') | KeyCode::Char('=') => app.expand_all(true),
        KeyCode::Char('-') => app.expand_all(false),
        _ => {}
    }
}

fn composer_key(app: &mut App, key: KeyEvent, shift: bool) {
    match key.code {
        KeyCode::Enter if shift => app.newline(),
        KeyCode::Enter => app.submit(),
        KeyCode::Char('u') if key.modifiers.contains(KeyModifiers::CONTROL) => {
            app.clear_composer();
        }
        KeyCode::Char(c) if !key.modifiers.contains(KeyModifiers::CONTROL) => {
            app.insert_str(&c.to_string());
        }
        KeyCode::Backspace => app.backspace(),
        KeyCode::Delete => app.delete_forward(),
        KeyCode::Left => app.move_left(),
        KeyCode::Right => app.move_right(),
        KeyCode::Up => app.move_up(),
        KeyCode::Down => app.move_down(),
        KeyCode::Home => app.cc = 0,
        KeyCode::End => app.cc = app.lines[app.cl].chars().count(),
        _ => {}
    }
}

fn handle_mouse(app: &mut App, m: MouseEvent) {
    match m.kind {
        MouseEventKind::ScrollUp => app.scroll_by(-3),
        MouseEventKind::ScrollDown => app.scroll_by(3),
        MouseEventKind::Down(_) => {
            // click in the transcript area focuses the transcript,
            // anywhere else focuses the composer
            let row = m.row as usize;
            if row < app.view_h && !app.focus_transcript {
                app.toggle_focus();
            } else if row >= app.view_h && app.focus_transcript {
                app.toggle_focus();
            }
        }
        _ => {}
    }
}
