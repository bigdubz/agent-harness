//! Tiny markdown-ish renderer for assistant text, mirroring style.py:
//! headings bold+cyan, bullets/numbers cyan, code spans yellow, code
//! fences and their content dim. Then word-wrapped to `width`.

use ratatui::style::{Color, Modifier, Style};
use ratatui::text::{Line, Span};

use crate::wrap::wrap_spans;

fn heading_style() -> Style {
    Style::default().fg(Color::Cyan).add_modifier(Modifier::BOLD)
}

fn bullet_style() -> Style {
    Style::default().fg(Color::Cyan)
}

fn code_style() -> Style {
    Style::default().fg(Color::Yellow)
}

fn bold_style() -> Style {
    Style::default().add_modifier(Modifier::BOLD)
}

fn italic_style() -> Style {
    Style::default().add_modifier(Modifier::ITALIC)
}

/// Parse `**bold**`, `*italic*` and `` `code` `` into styled spans.
/// All indexing is char-based (no byte/char mixups with unicode text).
fn inline_spans(text: &str) -> Vec<Span<'static>> {
    let chars: Vec<char> = text.chars().collect();
    let mut out: Vec<Span<'static>> = Vec::new();
    let mut buf = String::new();
    let mut i = 0;
    let flush = |buf: &mut String, out: &mut Vec<Span<'static>>| {
        if !buf.is_empty() {
            out.push(Span::raw(std::mem::take(buf)));
        }
    };
    while i < chars.len() {
        if chars[i] == '`' {
            if let Some(end) = chars[i + 1..].iter().position(|&c| c == '`') {
                flush(&mut buf, &mut out);
                let piece: String = chars[i + 1..i + 1 + end].iter().collect();
                out.push(Span::styled(piece, code_style()));
                i += end + 2;
                continue;
            }
        } else if chars[i] == '*' && chars.get(i + 1) == Some(&'*') {
            let mut j = i + 2;
            let mut close = None;
            while j + 1 < chars.len() {
                if chars[j] == '*' && chars[j + 1] == '*' {
                    close = Some(j);
                    break;
                }
                j += 1;
            }
            if let Some(j) = close {
                flush(&mut buf, &mut out);
                let piece: String = chars[i + 2..j].iter().collect();
                out.push(Span::styled(piece, bold_style()));
                i = j + 2;
                continue;
            }
        } else if chars[i] == '*' {
            let mut j = i + 1;
            while j < chars.len() && chars[j] != '*' {
                j += 1;
            }
            if j < chars.len() {
                let inner: String = chars[i + 1..j].iter().collect();
                if !inner.is_empty() && !inner.starts_with(' ') && !inner.ends_with(' ') {
                    flush(&mut buf, &mut out);
                    out.push(Span::styled(inner, italic_style()));
                    i = j + 1;
                    continue;
                }
            }
        }
        buf.push(chars[i]);
        i += 1;
    }
    flush(&mut buf, &mut out);
    out
}

/// Render markdown-ish text into wrapped Lines (no selection marker).
pub fn render(text: &str, width: usize) -> Vec<Line<'static>> {
    let mut out: Vec<Line<'static>> = Vec::new();
    let mut in_code = false;
    for line in text.split('\n') {
        let stripped = line.trim_start();
        if stripped.starts_with("```") {
            in_code = !in_code;
            out.extend(wrap_spans(
                vec![Span::styled(line.to_string(), ratatui::style::Style::default().add_modifier(Modifier::DIM))],
                width,
            ));
            continue;
        }
        if in_code {
            out.extend(wrap_spans(
                vec![Span::styled(line.to_string(), ratatui::style::Style::default().add_modifier(Modifier::DIM))],
                width,
            ));
            continue;
        }
        let spans = if let Some((indent, h)) = heading(line) {
            let mut v = vec![Span::raw(indent)];
            v.push(Span::styled(h.to_string(), heading_style()));
            v
        } else if let Some((indent, marker, rest)) = list_marker(line, true) {
            let mut v = vec![Span::raw(indent), Span::styled(marker, bullet_style())];
            v.extend(inline_spans(rest));
            v
        } else if let Some((indent, marker, rest)) = list_marker(line, false) {
            let mut v = vec![Span::raw(indent), Span::styled(marker, bullet_style())];
            v.extend(inline_spans(rest));
            v
        } else {
            inline_spans(line)
        };
        out.extend(wrap_spans(spans, width));
    }
    out
}

fn heading(line: &str) -> Option<(String, &str)> {
    let indent_len = line.len() - line.trim_start().len();
    let t = &line[indent_len..];
    let hashes = t.len() - t.trim_start_matches('#').len();
    if !(1..=6).contains(&hashes) {
        return None;
    }
    let rest = &t[hashes..];
    if !rest.starts_with(' ') {
        return None;
    }
    let text = rest.trim().trim_end_matches('#').trim();
    Some((line[..indent_len].to_string(), text))
}

/// "- item", "* item", "+ item" (unordered) or "1. item" (ordered).
fn list_marker(line: &str, unordered: bool) -> Option<(String, String, &str)> {
    let indent_len = line.len() - line.trim_start().len();
    let t = &line[indent_len..];
    if unordered {
        let b = t.chars().next()?;
        if !matches!(b, '-' | '*' | '+') {
            return None;
        }
        let rest = &t[1..];
        if !rest.starts_with(' ') {
            return None;
        }
        Some((line[..indent_len].to_string(), b.to_string(), rest.trim_start()))
    } else {
        let digits = t.len() - t.trim_start_matches(|c: char| c.is_ascii_digit()).len();
        if digits == 0 || digits > 3 {
            return None;
        }
        let rest = &t[digits..];
        if !rest.starts_with('.') && !rest.starts_with(')') {
            return None;
        }
        let after = &rest[1..];
        if !after.starts_with(' ') {
            return None;
        }
        Some((
            line[..indent_len].to_string(),
            format!("{}.{}", &t[..digits], &rest[..1]),
            after.trim_start(),
        ))
    }
}