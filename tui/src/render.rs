//! All drawing: transcript (with collapsible sections), composer, footer.

use ratatui::Frame;
use ratatui::layout::{Constraint, Layout, Position, Rect as LRect};
use ratatui::style::{Color, Modifier, Style};
use ratatui::text::{Line, Span};
use ratatui::widgets::{Block, Paragraph, Wrap};

use unicode_width::UnicodeWidthStr;

use crate::app::{App, ComposerMode, Item, ItemKind, ToolCall};
use crate::markdown;
use crate::wrap::{hard_wrap, truncate, wrap_spans};

static PROBE_DONE: std::sync::atomic::AtomicBool = std::sync::atomic::AtomicBool::new(false);

pub const SPINNER_FRAMES: [&str; 10] = ["⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏"];

/// The confirm/ask banner text wrapped into rows (capped so a huge
/// command can't eat the whole screen — the tail is cut, not scrolled).
fn banner_rows(app: &App, width: usize) -> Vec<String> {
    let text = match (&app.confirm_info, &app.ask_info) {
        (Some(c), _) => c.as_str(),
        (_, Some(q)) => q.as_str(),
        _ => return Vec::new(),
    };
    let mut rows: Vec<String> = Vec::new();
    for r in hard_wrap(text, width) {
        rows.push(r);
        if rows.len() >= 4 {
            break;
        }
    }
    rows
}

/// Composer height = border + banner rows + every composer line as it
/// will actually wrap. Capped; the render side scrolls to the cursor
/// when the cap kicks in.
pub fn composer_height(app: &App) -> u16 {
    let inner_w = app.view_w.saturating_sub(2).max(1) as usize;
    let mut rows: usize = 0;
    for l in &app.lines {
        rows += hard_wrap(l, inner_w).len();
    }
    rows += banner_rows(app, inner_w).len();
    ((rows as u16) + 2).clamp(3, 12)
}

pub fn draw(app: &mut App, f: &mut Frame) {
    let area = f.area();
    if std::env::var("CHATUI_DEBUG").is_ok()
        && !PROBE_DONE.load(std::sync::atomic::Ordering::Relaxed)
    {
        PROBE_DONE.store(true, std::sync::atomic::Ordering::Relaxed);
        eprintln!("[chatui] draw area: {area:?}");
    }
    app.view_w = area.width.saturating_sub(2) as usize; // transcript is borderless; conservative
    let chunks = Layout::vertical([
        Constraint::Min(1),
        Constraint::Length(composer_height(app)),
        Constraint::Length(1),
    ])
    .split(area);
    app.view_h = chunks[0].height as usize;
    render_transcript(app, f, chunks[0]);
    render_composer(app, f, chunks[1]);
    render_slash(app, f, chunks[1]);
    render_footer(app, f, chunks[2]);
}

// --- transcript ---

/// One-line summary of a tool call for its collapsed header.
fn tool_summary(name: &str, args: &str) -> String {
    let v: serde_json::Value = serde_json::from_str(args).unwrap_or_default();
    let s = |key: &str| {
        v.get(key)
            .and_then(|x| x.as_str())
            .unwrap_or("")
            .to_string()
    };
    let summary = match name {
        "run_command" => s("command").lines().next().unwrap_or("").to_string(),
        "web_search" => s("query"),
        "fetch_source" => s("url"),
        "edit_file" => format!("{} {}", s("action"), s("path")),
        "send_to" => format!("{}: {}", s("service"), s("message")),
        "ask_user" => s("question"),
        "read_memory" => {
            if v.get("list_sections").and_then(|x| x.as_bool()) == Some(true) {
                "toc".into()
            } else {
                s("section")
            }
        }
        "update_memory" => format!("{} {}", s("action"), s("section")),
        _ => args.to_string(),
    };
    truncate(summary.trim(), 70)
}

/// (past-tense summary, in-progress label) for a bundle of `n` calls.
fn bundle_labels(name: &str, n: usize) -> (String, String) {
    match name {
        "run_command" => (
            format!("ran {n} {}", if n == 1 { "command" } else { "commands" }),
            "running a command".into(),
        ),
        "fetch_source" => (
            format!("fetched {n} {}", if n == 1 { "site" } else { "sites" }),
            "fetching a site".into(),
        ),
        "web_search" => (
            format!("ran {n} {}", if n == 1 { "search" } else { "searches" }),
            "searching".into(),
        ),
        "read_memory" => (
            format!("read memory {n} {}", if n == 1 { "time" } else { "times" }),
            "reading memory".into(),
        ),
        "update_memory" => (
            format!(
                "updated memory {n} {}",
                if n == 1 { "time" } else { "times" }
            ),
            "updating memory".into(),
        ),
        "edit_file" => (
            format!("made {n} {}", if n == 1 { "edit" } else { "edits" }),
            "editing a file".into(),
        ),
        "send_to" => (
            format!("sent {n} {}", if n == 1 { "message" } else { "messages" }),
            "sending a message".into(),
        ),
        "ask_user" => (
            format!(
                "asked {n} {}",
                if n == 1 { "question" } else { "questions" }
            ),
            "asking a question".into(),
        ),
        _ => (format!("ran {n} {name} calls"), "running a tool".into()),
    }
}

/// Prefix every line with `pad` columns. Must be applied AFTER wrapping
/// (wrap at width - pad first) so the padded lines can't overflow and
/// get re-wrapped by Paragraph — same reason as the item indent.
fn pad_lines(lines: Vec<Line<'static>>, pad: &str) -> Vec<Line<'static>> {
    lines
        .into_iter()
        .map(|l| {
            let mut spans = vec![Span::raw(pad.to_string())];
            spans.extend(l.spans);
            Line::from(spans)
        })
        .collect()
}

/// "42s" / "1m 05s" — the shared duration format for all the timings.
fn fmt_duration(secs: f64) -> String {
    let s = secs.max(0.0) as u64;
    if s < 60 {
        format!("{s}s")
    } else {
        format!("{}m {:02}s", s / 60, s % 60)
    }
}

/// Dim " · Xs" stamp from a tool group's per-call timings (the sum of
/// whatever has finished); None while no call has a timing yet.
fn elapsed_stamp(calls: &[ToolCall]) -> Option<Span<'static>> {
    let es: Vec<f64> = calls.iter().filter_map(|c| c.elapsed).collect();
    if es.is_empty() {
        return None;
    }
    let total: f64 = es.iter().sum();
    Some(Span::styled(
        format!(" · {}", fmt_duration(total)),
        Style::default().add_modifier(Modifier::DIM),
    ))
}

/// The response's total-time stamp ("· 42s" / "· 1m 05s"), right-aligned
/// on the response's last line — or on its own line when there's no room
/// left (a re-wrapped overflow would desync the scroll math by a line).
fn append_elapsed(lines: &mut Vec<Line<'static>>, secs: f64, width: usize) {
    let label = format!("· {}", fmt_duration(secs));
    let d = Style::default().add_modifier(Modifier::DIM | Modifier::ITALIC);
    let w = UnicodeWidthStr::width(label.as_str());
    let last_w = lines
        .last()
        .map(|l| {
            l.spans
                .iter()
                .map(|sp| UnicodeWidthStr::width(sp.content.as_ref()))
                .sum::<usize>()
        })
        .unwrap_or(0);
    let pad = width.saturating_sub(w + last_w);
    if pad >= 1 {
        if let Some(last) = lines.last_mut() {
            last.spans.push(Span::raw(" ".repeat(pad)));
            last.spans.push(Span::styled(label, d));
            return;
        }
    }
    lines.push(Line::from(vec![
        Span::raw(" ".repeat(width.saturating_sub(w))),
        Span::styled(label, d),
    ]));
}

/// Expanded detail of one call: pretty-printed args + result.
fn call_detail(c: &ToolCall, running: bool, width: usize, d: Style) -> Vec<Line<'static>> {
    let mut lines: Vec<Line<'static>> = Vec::new();
    if !c.args.is_empty() {
        let obj = serde_json::from_str::<serde_json::Value>(&c.args)
            .ok()
            .and_then(|v| v.as_object().cloned());
        match obj {
            // pretty: one "**param**: value" block per argument
            Some(obj) if !obj.is_empty() => {
                let key_style = Style::default().add_modifier(Modifier::BOLD);
                for (k, val) in obj {
                    let text = match val {
                        serde_json::Value::String(s) => s,
                        other => other.to_string(),
                    };
                    for (i, part) in text.split('\n').enumerate() {
                        if i == 0 {
                            lines.extend(wrap_spans(
                                vec![
                                    Span::styled(format!("  {k}: "), key_style),
                                    Span::raw(part.to_string()),
                                ],
                                width,
                            ));
                        } else {
                            lines.extend(wrap_spans(vec![Span::raw(format!("  {part}"))], width));
                        }
                    }
                }
            }
            // not parseable (e.g. mid-stream partial json): raw
            // fallback, full text — no truncation, wrap_spans keeps
            // newlines as hard breaks (hana: show everything)
            _ => lines.extend(wrap_spans(
                vec![Span::styled(format!("  {}", c.args), d)],
                width,
            )),
        }
    }
    match &c.result {
        Some(r) => {
            let r = r.trim_end();
            if !r.is_empty() {
                lines.push(Line::raw(""));
                lines.extend(wrap_spans(vec![Span::raw(r.to_string())], width));
            }
        }
        None => lines.push(Line::from(vec![Span::styled(
            if running {
                "(running…)"
            } else {
                "(cancelled)"
            }
            .to_string(),
            d,
        )])),
    }
    lines
}

/// Subtask children of the Work header at `idx`: the consecutive
/// Thinking/Tool items that follow it in the flat list (whether or
/// not they're currently hidden — the header's summary counts them).
pub fn kids_of<'a>(items: &'a [Item], idx: usize) -> &'a [Item] {
    let mut end = idx + 1;
    while end < items.len()
        && matches!(
            items[end].kind,
            ItemKind::Thinking { .. } | ItemKind::Tool { .. }
        )
    {
        end += 1;
    }
    &items[(idx + 1).min(end)..end]
}

/// Per-item visibility: a Thinking/Tool child is hidden while its
/// parent Work group is collapsed. Everything else is visible.
pub fn hidden_mask(items: &[Item]) -> Vec<bool> {
    let mut out = Vec::with_capacity(items.len());
    let mut hidden = false;
    for it in items {
        match &it.kind {
            ItemKind::Work { expanded } => {
                hidden = !*expanded;
                out.push(false);
            }
            ItemKind::Thinking { .. } | ItemKind::Tool { .. } => out.push(hidden),
            _ => {
                hidden = false;
                out.push(false);
            }
        }
    }
    out
}

/// Render one item's lines (no selection marker, no separator).
/// Indentation ladder: responses/user messages flush left, the group
/// header one level (4), its subtask children two levels (8); status
/// lines keep the old single level. `tick` drives the work-group
/// ellipses animation while a group is live.
pub fn item_lines(item: &Item, kids: &[Item], width: usize, tick: u64) -> Vec<Line<'static>> {
    let response = matches!(item.kind, ItemKind::User(_) | ItemKind::Assistant { .. });
    let indent = match item.kind {
        ItemKind::Work { .. } => "    ",
        ItemKind::Thinking { .. } | ItemKind::Tool { .. } => "        ",
        _ if response => "",
        _ => "    ",
    };
    let inner_w = width.saturating_sub(UnicodeWidthStr::width(indent));
    let mut lines = item_body(item, kids, inner_w, tick);
    if !indent.is_empty() {
        for l in lines.iter_mut() {
            let mut spans = vec![Span::raw(indent.to_string())];
            spans.append(&mut l.spans);
            *l = Line::from(spans);
        }
    }
    lines
}

fn item_body(item: &Item, kids: &[Item], width: usize, tick: u64) -> Vec<Line<'static>> {
    let d = Style::default().add_modifier(Modifier::DIM);
    match &item.kind {
        ItemKind::Status(t) => wrap_spans(vec![Span::styled(format!("[{t}]"), d)], width),
        ItemKind::User(t) => {
            // wrap 2 cols narrower: the "❯ " prefix and the hanging indent
            // are added around it, and the marker column is added on top —
            // without this the line overflows and Paragraph re-wraps it,
            // desyncing the scroll math by a line
            let mut lines = wrap_spans(
                vec![
                    Span::styled(
                        "❯ ",
                        Style::default()
                            .fg(Color::Cyan)
                            .add_modifier(Modifier::BOLD),
                    ),
                    Span::raw(t.clone()),
                ],
                width.saturating_sub(2),
            );
            // hanging indent for continuation lines
            for l in lines.iter_mut().skip(1) {
                let mut spans = vec![Span::raw("  ")];
                spans.append(&mut l.spans);
                *l = Line::from(spans);
            }
            lines
        }
        ItemKind::Assistant { text, elapsed } => {
            // same as above: reserve 2 cols for the ◆ prefix so the
            // prefixed first line doesn't overflow the reserved width
            let mut lines = markdown::render(text, width.saturating_sub(2));
            // symbol prefix so model replies stand out from user text
            if let Some(first) = lines.first_mut() {
                let mut spans = vec![Span::styled(
                    "◆ ",
                    Style::default()
                        .fg(Color::Magenta)
                        .add_modifier(Modifier::BOLD),
                )];
                spans.append(&mut first.spans);
                *first = Line::from(spans);
            }
            if let Some(secs) = elapsed {
                append_elapsed(&mut lines, *secs, width);
            }
            lines
        }
        ItemKind::Thinking {
            text,
            expanded,
            done,
            elapsed,
        } => {
            let label = if !*done {
                "thinking…".to_string()
            } else if let Some(e) = elapsed {
                format!("thought for {}", fmt_duration(*e))
            } else {
                "thinking".to_string()
            };
            let header = Span::styled(format!("● {label}"), d.add_modifier(Modifier::ITALIC));
            if !*expanded {
                vec![Line::from(header)]
            } else {
                // body indented one level under the header, same as
                // expanded tool-call details
                let mut lines = vec![Line::from(header)];
                let det_w = width.saturating_sub(4);
                lines.extend(pad_lines(
                    wrap_spans(vec![Span::styled(text.clone(), d)], det_w),
                    "    ",
                ));
                lines
            }
        }
        ItemKind::Tool {
            name,
            calls,
            expanded,
            done,
        } => {
            let n_done = calls.iter().filter(|c| c.result.is_some()).count();
            let bundle = calls.len() > 1;

            let mut header = vec![Span::styled(
                "● ",
                Style::default()
                    .fg(Color::Green)
                    .add_modifier(Modifier::BOLD),
            )];

            // collapsed single call: "● name  summary …" (as before bundling)
            if !bundle && !*expanded {
                header.push(Span::styled(
                    name.clone(),
                    Style::default().add_modifier(Modifier::BOLD),
                ));
                if let Some(c) = calls.first() {
                    header.push(Span::styled(
                        format!("  {}", tool_summary(name, &c.args)),
                        d,
                    ));
                }
                if !*done {
                    header.push(Span::styled(" …".to_string(), d));
                }
                if let Some(stamp) = elapsed_stamp(calls) {
                    header.push(stamp);
                }
                return vec![Line::from(header)];
            }

            if bundle {
                // bundled: "ran N commands" (+ a live "running a command"
                // line while the next call streams); n_done == 0 only
                // happens while the very first call is still open
                if n_done > 0 {
                    let (summary, _) = bundle_labels(name, n_done);
                    header.push(Span::styled(
                        summary,
                        Style::default().add_modifier(Modifier::BOLD),
                    ));
                    if *done {
                        if let Some(stamp) = elapsed_stamp(calls) {
                            header.push(stamp);
                        }
                    }
                } else {
                    let (_, prog) = bundle_labels(name, calls.len());
                    header.push(Span::styled(prog, d.add_modifier(Modifier::ITALIC)));
                }
                let mut lines = vec![Line::from(header)];
                if *expanded || n_done > 0 {
                    if !*done {
                        let (_, prog) = bundle_labels(name, calls.len());
                        lines.push(Line::from(vec![Span::styled(
                            format!("    {prog} …"),
                            d.add_modifier(Modifier::ITALIC),
                        )]));
                    }
                    if *expanded {
                        // per-call details sit one indent level under the
                        // bundle header: wrap narrower, then pad, so the
                        // padded lines never re-wrap (see pad_lines)
                        let det_w = width.saturating_sub(4);
                        for (i, c) in calls.iter().enumerate() {
                            // every call gets its own header (call 1
                            // included) so results never float between a
                            // headerless block and the next separator;
                            // a blank line separates blocks, but not
                            // after the last one
                            if i > 0 {
                                lines.push(Line::raw(""));
                            }
                            lines.extend(pad_lines(
                                vec![Line::from(vec![Span::styled(
                                    format!("── call {} ──", i + 1),
                                    d,
                                )])],
                                "    ",
                            ));
                            lines.extend(pad_lines(
                                call_detail(c, !*done && c.result.is_none(), det_w, d),
                                "    ",
                            ));
                        }
                    }
                }
                lines
            } else {
                // single call, expanded: name header + full args/result
                header.push(Span::styled(
                    name.clone(),
                    Style::default().add_modifier(Modifier::BOLD),
                ));
                let mut lines = vec![Line::from(header)];
                if let Some(c) = calls.first() {
                    // same one-indent-level-under-header rule as bundles
                    let det_w = width.saturating_sub(4);
                    lines.extend(pad_lines(call_detail(c, !*done, det_w, d), "    "));
                }
                lines
            }
        }
        ItemKind::Work { .. } => {
            // the group header: live → the current task with an
            // ellipses animation before the dot; done → "N steps · Xs"
            let live = kids.iter().any(|k| match &k.kind {
                ItemKind::Thinking { done, .. } => !*done,
                ItemKind::Tool { done, .. } => !*done,
                _ => false,
            });
            let mut spans = vec![];
            if live {
                let frame = SPINNER_FRAMES[(tick % SPINNER_FRAMES.len() as u64) as usize];
                spans.push(Span::styled(format!("{frame} "), d));
            }
            // fixed rgb, not Color::Green: theme palettes (noctalia)
            // remap ANSI green to blue-ish, and bold made it read as
            // another response marker. light-ish gray, theme-proof
            spans.push(Span::styled(
                "● ",
                Style::default().fg(Color::Rgb(150, 150, 150)),
            ));
            if live {
                // the current subtask is always the last one
                let label = kids.last().map(|k| match &k.kind {
                    ItemKind::Thinking { .. } => "thinking…".to_string(),
                    ItemKind::Tool { name, calls, .. } => {
                        let open = calls
                            .iter()
                            .filter(|c| c.result.is_none() && !c.closed)
                            .count();
                        bundle_labels(name, open.max(1)).1.to_string()
                    }
                    _ => "working…".to_string(),
                });
                spans.push(Span::styled(
                    label.unwrap_or_else(|| "working…".into()),
                    d.add_modifier(Modifier::ITALIC),
                ));
            } else {
                let steps = kids.len();
                let secs: f64 = kids
                    .iter()
                    .map(|k| match &k.kind {
                        ItemKind::Thinking { elapsed, .. } => elapsed.unwrap_or(0.0),
                        ItemKind::Tool { calls, .. } => {
                            calls.iter().filter_map(|c| c.elapsed).sum::<f64>()
                        }
                        _ => 0.0,
                    })
                    .sum();
                // dim, not bold: an indented group summary must not
                // out-shout the actual response text above it
                spans.push(Span::styled(
                    format!(
                        "{} {}",
                        steps,
                        if steps == 1 { "step" } else { "steps" }
                    ),
                    d,
                ));
                if secs > 0.0 {
                    spans.push(Span::styled(
                        format!(" · {}", fmt_duration(secs)),
                        Style::default().add_modifier(Modifier::DIM | Modifier::ITALIC),
                    ));
                }
            }
            vec![Line::from(spans)]
        }
    }
}

/// Height of one item including its pad rows (one above + one below —
/// must match render_transcript or reveal_selected drifts a line per
/// item). Hidden children (collapsed group) occupy zero rows.
pub fn item_height_at(items: &[Item], idx: usize, hidden: &[bool], width: usize) -> usize {
    if hidden.get(idx).copied().unwrap_or(false) {
        return 0;
    }
    let kids: &[Item] = if matches!(items[idx].kind, ItemKind::Work { .. }) {
        kids_of(items, idx)
    } else {
        &[]
    };
    item_lines(&items[idx], kids, width, 0).len() + 2
}

fn render_transcript(app: &mut App, f: &mut Frame, area: LRect) {
    // reserve 2 columns for the selection marker so wrapped lines
    // never overflow and get re-wrapped by the Paragraph
    let width = area.width.saturating_sub(2).max(1) as usize;
    let mut lines: Vec<Line<'static>> = Vec::new();
    // children of a collapsed group render nothing; the zebra parity
    // follows VISIBLE items so the stripes stay alternating
    let hidden = hidden_mask(&app.items);
    for (idx, item) in app.items.iter().enumerate() {
        if hidden[idx] {
            continue;
        }
        let sel = app.focus_transcript && idx == app.selected;
        let kids: &[Item] =
            if matches!(item.kind, ItemKind::Work { .. }) {
                kids_of(&app.items, idx)
            } else {
                &[]
            };
        let mut item_line_set = item_lines(item, kids, width, app.tick);
        // the marker column is reserved on EVERY line so continuation /
        // wrapped lines stay aligned with the item's first line
        for (i, l) in item_line_set.iter_mut().enumerate() {
            let span = if i == 0 && sel {
                Span::styled(
                    "▶ ".to_string(),
                    Style::default()
                        .fg(Color::Cyan)
                        .add_modifier(Modifier::BOLD),
                )
            } else {
                Span::raw("  ")
            };
            let mut spans = vec![span];
            spans.append(&mut l.spans);
            *l = Line::from(spans);
        }
        if item_line_set.is_empty() {
            item_line_set.push(Line::raw(""));
        }
        // role washes (chat-app style, zebra retired): user messages
        // get a deep teal band, responses a deep plum one, and the
        // agent's own work (group headers, subtask children, status
        // lines) a neutral graphite — every block is tinted, so the
        // speakers and the machinery read apart at a glance. each
        // block still owns one pad row above and below its content;
        // the gap between blocks is just their two pads stacked.
        let area_w = area.width as usize;
        let bg = match item.kind {
            // warm vs cool: the two speaker washes sit on opposite
            // sides of the temperature wheel, which reads at a glance
            // where two cool hues (the old teal/plum) did not
            ItemKind::User(_) => Style::default().bg(Color::Rgb(30, 24, 19)),
            ItemKind::Assistant { .. } => Style::default().bg(Color::Rgb(19, 22, 33)),
            _ => Style::default().bg(Color::Rgb(24, 24, 27)),
        };
        let pad = || Line::styled(" ".repeat(area_w), bg);
        for l in item_line_set.iter_mut() {
            l.style = bg;
            let w: usize = l
                .spans
                .iter()
                .map(|sp| UnicodeWidthStr::width(sp.content.as_ref()))
                .sum();
            if w < area_w {
                l.spans.push(Span::raw(" ".repeat(area_w - w)));
            }
        }
        lines.push(pad());
        lines.extend(item_line_set);
        lines.push(pad());
    }
    app.total_lines = lines.len();

    let max = app.max_scroll();
    if app.follow {
        app.scroll = max;
    } else if app.scroll > max {
        app.scroll = max;
    }

    let p = Paragraph::new(lines)
        .wrap(Wrap { trim: false })
        .scroll((app.scroll as u16, 0));
    f.render_widget(p, area);
}

// --- composer ---

fn render_composer(app: &mut App, f: &mut Frame, area: LRect) {
    let title = match app.mode {
        ComposerMode::Chat => "message",
        ComposerMode::Confirm(_) => "run_command — accept?",
        ComposerMode::Ask(_) => "ask_user",
    };
    let border_style = if app.focus_transcript {
        Style::default().add_modifier(Modifier::DIM)
    } else {
        Style::default().fg(Color::Cyan)
    };
    let block = Block::bordered()
        .title(format!(" {title} "))
        .border_style(border_style);
    let inner = block.inner(area);
    f.render_widget(block, area);
    if inner.width == 0 || inner.height == 0 {
        return;
    }
    let width = inner.width as usize;

    // banner (confirm/ask context) takes the top rows if present
    let banner: Vec<String> = banner_rows(app, width);

    // hard-wrap the composer lines; remember where the cursor lands
    let mut rows: Vec<(Line<'static>, usize, usize)> = Vec::new(); // (line, logical, col-start)
    let mut cursor_row: Option<usize> = None;
    for (li, line) in app.lines.iter().enumerate() {
        let chunks = hard_wrap(line, width);
        let mut col = 0;
        for chunk in chunks {
            let is_cursor_line = li == app.cl;
            let mut spans: Vec<Span<'static>> = Vec::new();
            if is_cursor_line && app.cc >= col && app.cc <= col + chunk.chars().count() {
                // split the chunk at the cursor for exact placement
                let chars: Vec<char> = chunk.chars().collect();
                let at = (app.cc - col).min(chars.len());
                let style = if app.focus_transcript {
                    Style::default()
                } else {
                    Style::default()
                };
                spans.push(Span::styled(chars[..at].iter().collect::<String>(), style));
                if at < chars.len() {
                    spans.push(Span::styled(chars[at..].iter().collect::<String>(), style));
                }
                cursor_row = Some(rows.len() + banner.len());
            } else {
                spans.push(Span::raw(chunk.clone()));
            }
            rows.push((Line::from(spans), li, col));
            col += chunk.chars().count();
        }
    }

    let text_area_height = inner.height;
    let body_h = text_area_height.saturating_sub(banner.len() as u16) as usize;

    // keep the cursor row visible; cursor_row counts banner rows,
    // so convert to a body-row index before the scroll math
    let top = match cursor_row {
        Some(cr) => {
            let b = cr.saturating_sub(banner.len());
            if b >= body_h { b + 1 - body_h } else { 0 }
        }
        None => 0,
    };

    let mut out: Vec<Line<'static>> = Vec::new();
    for b in &banner {
        out.push(Line::from(vec![Span::styled(
            b.clone(),
            Style::default().fg(Color::Yellow),
        )]));
    }
    let dim_style = Style::default().add_modifier(Modifier::DIM);
    let empty = app.lines.len() == 1 && app.lines[0].is_empty();
    for (i, (line, _, _)) in rows.iter().enumerate().skip(top) {
        if out.len() >= text_area_height as usize {
            break;
        }
        if empty && i == 0 && app.mode == ComposerMode::Chat && banner.is_empty() {
            out.push(Line::from(vec![Span::styled("message…", dim_style)]));
        } else {
            out.push(line.clone());
        }
        if out.len() >= text_area_height as usize {
            break;
        }
    }

    let p = Paragraph::new(out);
    f.render_widget(p, inner);

    if let Some(cr) = cursor_row {
        // cr counts banner rows; body rows are indexed separately
        let b = cr.saturating_sub(banner.len());
        if b >= top && !rows.is_empty() {
            let y = inner.y + (cr - top) as u16;
            let (_, _, col_start) = &rows[b.min(rows.len() - 1)];
            let col_in_chunk = app.cc.saturating_sub(*col_start);
            let before: String = rows[b.min(rows.len() - 1)]
                .0
                .spans
                .iter()
                .map(|s| s.content.as_ref())
                .collect::<Vec<_>>()
                .join("")
                .chars()
                .take(col_in_chunk)
                .collect();
            let x = inner.x + UnicodeWidthStr::width(before.as_str()) as u16;
            f.set_cursor_position(Position::new(x.min(inner.right().saturating_sub(1)), y));
        }
    }
}

// --- slash command palette ---

/// Dropdown floating above the composer while a slash word is being
/// typed. Stateless: everything comes from app.slash_matches(); the
/// selection rides Enter (complete/run), Tab (cycle), Esc (dismiss).
fn render_slash(app: &App, f: &mut Frame, composer: LRect) {
    if !app.slash_open() {
        return;
    }
    let m = app.slash_matches();
    let n = m.len().min(6);
    let h = n as u16;
    if composer.y < h || composer.width < 8 {
        return; // no room above the composer
    }
    let sel = app.slash_sel.min(n - 1);
    // widest row + 2 padding cols, capped at the composer width
    let w = m
        .iter()
        .take(n)
        .map(|(name, desc, _)| {
            UnicodeWidthStr::width(format!("/{name}  {desc}").as_str()) as u16 + 2
        })
        .max()
        .unwrap_or(10)
        .min(composer.width);
    let y = composer.y - h;
    // solid backing so transcript text doesn't bleed through
    f.render_widget(
        Block::new().style(Style::default().bg(Color::Black)),
        LRect::new(0, y, w, h),
    );
    for (i, (name, desc, _)) in m.iter().take(n).enumerate() {
        let row = LRect::new(0, y + i as u16, w, 1);
        let text = format!(" /{name}  {desc}");
        // pad to full width so the row style covers every cell
        let padded = format!("{:<w$}", truncate(&text, w as usize), w = w as usize);
        let style = if i == sel {
            Style::default().add_modifier(Modifier::REVERSED)
        } else {
            Style::default().add_modifier(Modifier::DIM)
        };
        f.render_widget(Paragraph::new(padded).style(style), row);
    }
}

// --- footer ---

fn phase_label(phase: &Option<String>) -> &'static str {
    match phase.as_deref() {
        Some("thinking") => "thinking",
        Some("responding") => "responding",
        Some("tool") => "calling tool",
        _ => "working",
    }
}

fn render_footer(app: &mut App, f: &mut Frame, area: LRect) {
    let width = area.width as usize;
    let mut left: Vec<Span<'static>> = Vec::new();

    let hint = match app.mode {
        ComposerMode::Confirm(_) => "y = run · n = reject · text = note   (enter)",
        ComposerMode::Ask(_) => "type an answer   (enter)",
        ComposerMode::Chat => {
            if app.focus_transcript {
                "k/j select · enter expand/collapse · +/- all · home/end · tab: composer"
            } else if app.temporary {
                "enter send · ctrl+g newline · tab: transcript · ctrl+s save · / for commands · ctrl+c quit"
            } else {
                "enter send · ctrl+g newline · tab: transcript · / for commands · ctrl+c quit"
            }
        }
    };
    if !app.busy || app.mode != ComposerMode::Chat {
        left.push(Span::styled(
            hint,
            Style::default().add_modifier(Modifier::DIM),
        ));
    }

    let mut right = String::new();
    if app.busy {
        let frame = SPINNER_FRAMES[(app.tick % SPINNER_FRAMES.len() as u64) as usize];
        let prog = app
            .progress
            .as_deref()
            .map(|p| format!(" · {p}"))
            .unwrap_or_default();
        right.push_str(&format!("{frame} {}{prog}  ", phase_label(&app.phase)));
    }
    if let Some(s) = &app.last_stats {
        if !right.is_empty() {
            right.push_str("  ");
        }
        right.push_str(s);
    }
    if let Some((used, total)) = app.ctx {
        let pct = 100 * used / total.max(1);
        if !right.is_empty() {
            right.push_str("  ");
        }
        right.push_str(&format!("ctx {used}/{total} ({pct}%)"));
    }

    let left_w: usize = left
        .iter()
        .map(|s| UnicodeWidthStr::width(s.content.as_ref()))
        .sum();
    // never let the right side run off the edge; keep a 1-col gap
    let avail = width.saturating_sub(left_w + 1);
    let right = if UnicodeWidthStr::width(right.as_str()) > avail {
        truncate(&right, avail)
    } else {
        right
    };
    let right_w = UnicodeWidthStr::width(right.as_str());
    let pad = width.saturating_sub(left_w + right_w);
    let mut spans = left;
    if !right.is_empty() {
        spans.push(Span::raw(" ".repeat(pad)));
        spans.push(Span::styled(
            right,
            Style::default().add_modifier(Modifier::DIM),
        ));
    }
    let p = Paragraph::new(Line::from(spans));
    f.render_widget(p, area);
}
