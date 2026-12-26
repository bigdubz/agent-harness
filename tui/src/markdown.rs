//! Tiny markdown-ish renderer for assistant text, mirroring style.py:
//! headings bold+cyan, bullets/numbers cyan, code spans yellow, code
//! fences and their content dim. Then word-wrapped to `width`.

use ratatui::style::{Color, Modifier, Style};
use ratatui::text::{Line, Span};
use unicode_width::UnicodeWidthStr;

use crate::wrap::{truncate, wrap_spans};

fn heading_style() -> Style {
    Style::default()
        .fg(Color::Cyan)
        .add_modifier(Modifier::BOLD)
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
    let lines: Vec<&str> = text.split('\n').collect();
    let mut idx = 0;
    while idx < lines.len() {
        let line = lines[idx];
        let stripped = line.trim_start();
        // pipe table: header row + separator row (GFM). while streaming,
        // a half-typed table just renders as plain text until complete.
        if !in_code && stripped.contains('|') {
            if let Some((aligns, header, rows, end)) = parse_table(&lines, idx) {
                out.extend(render_table(&aligns, &header, &rows, width));
                idx = end;
                continue;
            }
        }
        // code fences and their content: dim, no inline parsing
        if stripped.starts_with("```") {
            in_code = !in_code;
            out.extend(wrap_spans(
                vec![Span::styled(
                    line.to_string(),
                    ratatui::style::Style::default().add_modifier(Modifier::DIM),
                )],
                width,
            ));
            idx += 1;
            continue;
        }
        if in_code {
            out.extend(wrap_spans(
                vec![Span::styled(
                    line.to_string(),
                    ratatui::style::Style::default().add_modifier(Modifier::DIM),
                )],
                width,
            ));
            idx += 1;
            continue;
        }
        {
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
        idx += 1;
    }
    out
}

// --- pipe tables ---

#[derive(Clone, Copy, PartialEq)]
enum Align {
    Left,
    Center,
    Right,
}

/// Split a pipe-table row on unescaped `|` (`\|` is a literal pipe).
/// Outer pipes produce empty edge cells and are dropped.
fn split_row(t: &str) -> Vec<String> {
    let mut cells: Vec<String> = Vec::new();
    let mut cur = String::new();
    let mut it = t.chars().peekable();
    while let Some(ch) = it.next() {
        if ch == '\\' && it.peek() == Some(&'|') {
            cur.push('|');
            it.next();
        } else if ch == '|' {
            cells.push(std::mem::take(&mut cur));
        } else {
            cur.push(ch);
        }
    }
    cells.push(cur);
    if cells.len() > 1 && cells[0].trim().is_empty() {
        cells.remove(0);
    }
    if cells.len() > 1 && cells[cells.len() - 1].trim().is_empty() {
        cells.pop();
    }
    cells
}

/// A separator row like `| :--- | :---: | ---: |` → per-column alignment.
fn parse_aligns(line: &str) -> Option<Vec<Align>> {
    let t = line.trim();
    if !t.contains('-') {
        return None;
    }
    let mut out = Vec::new();
    for c in split_row(t) {
        let c = c.trim();
        if c.is_empty() || !c.contains('-') || !c.chars().all(|ch| ch == ':' || ch == '-') {
            return None;
        }
        out.push(match (c.starts_with(':'), c.ends_with(':')) {
            (true, true) => Align::Center,
            (false, true) => Align::Right,
            _ => Align::Left,
        });
    }
    if out.is_empty() { None } else { Some(out) }
}

/// If `lines[i]` starts a pipe table, return
/// (aligns, header, body rows, index after the table).
fn parse_table(
    lines: &[&str],
    i: usize,
) -> Option<(Vec<Align>, Vec<String>, Vec<Vec<String>>, usize)> {
    let head = lines[i].trim();
    if !head.contains('|') {
        return None;
    }
    let next = lines.get(i + 1)?.trim();
    if next.is_empty() {
        return None;
    }
    let aligns = parse_aligns(next)?;
    let header = split_row(head);
    if header.is_empty() || aligns.len() != header.len() {
        return None;
    }
    let mut rows: Vec<Vec<String>> = Vec::new();
    let mut j = i + 2;
    while j < lines.len() {
        let l = lines[j].trim();
        if l.is_empty() || !l.contains('|') {
            break;
        }
        let mut row = split_row(l);
        row.resize(header.len(), String::new());
        rows.push(row);
        j += 1;
    }
    Some((aligns, header, rows, j))
}

/// Render one table row: `│ cell │ cell │`, cells truncated to fit.
fn table_row(
    cells: &[String],
    widths: &[usize],
    aligns: &[Align],
    dim: Style,
    header: bool,
) -> Line<'static> {
    let mut spans = vec![Span::styled("│".to_string(), dim)];
    for (i, c) in cells.iter().enumerate() {
        let w = widths[i];
        spans.push(Span::raw(" "));
        // only truncate when the DISPLAYED text overflows — measuring the
        // raw cell would turn `x` (raw width 3, displayed 1) into "…" in a
        // width-1 column
        let cell = c.trim();
        let t = if displayed_width(cell) <= w {
            cell.to_string()
        } else {
            truncate(cell, w)
        };
        let pad = w.saturating_sub(UnicodeWidthStr::width(t.as_str()));
        let (lp, rp) = match aligns[i] {
            Align::Left => (0, pad),
            Align::Right => (pad, 0),
            Align::Center => (pad / 2, pad - pad / 2),
        };
        if lp > 0 {
            spans.push(Span::raw(" ".repeat(lp)));
        }
        for sp in inline_spans(&t) {
            let mut st = sp.style;
            if header {
                st = st.add_modifier(Modifier::BOLD);
            }
            spans.push(Span::styled(sp.content, st));
        }
        if rp > 0 {
            spans.push(Span::raw(" ".repeat(rp)));
        }
        spans.push(Span::raw(" "));
        spans.push(Span::styled("│".to_string(), dim));
    }
    Line::from(spans)
}

/// A horizontal border: `┌───┬───┐` / `├───┼───┤` / `└───┴───┘`.
/// Each segment spans `w + 2` — a border cell must match a data cell's
/// full width (content + the 1-space padding on each side), or the
/// ┬/┼ joints drift off the │ columns.
fn table_border(l: &str, m: &str, r: &str, widths: &[usize], dim: Style) -> Line<'static> {
    let mut spans = vec![Span::styled(l.to_string(), dim)];
    for (i, w) in widths.iter().enumerate() {
        if i > 0 {
            spans.push(Span::styled(m.to_string(), dim));
        }
        spans.push(Span::styled("─".repeat(w + 2), dim));
    }
    spans.push(Span::styled(r.to_string(), dim));
    Line::from(spans)
}

/// Display width of a cell: inline markup (`code`, **bold**) is parsed
/// away when rendering, so it must not count toward the column width.
fn displayed_width(cell: &str) -> usize {
    let plain = cell.trim().replace('`', "").replace('*', "");
    UnicodeWidthStr::width(plain.as_str())
}

fn render_table(
    aligns: &[Align],
    header: &[String],
    rows: &[Vec<String>],
    width: usize,
) -> Vec<Line<'static>> {
    let dim = Style::default().add_modifier(Modifier::DIM);
    let n = aligns.len();
    // desired width per column = widest cell (floored at 1 so empty
    // columns still render as `│ │`; no fat min-width — hana's eyes
    // voted for the tight model-style fit)
    let mut widths = vec![1usize; n];
    for row in std::iter::once(header as &[String]).chain(rows.iter().map(|r| r.as_slice())) {
        for (i, c) in row.iter().enumerate().take(n) {
            widths[i] = widths[i].max(displayed_width(c));
        }
    }
    // fixed overhead: n+1 borders + 2 padding spaces per column
    let fixed = 3 * n + 1;
    let available = width.saturating_sub(fixed);
    // too wide: shrink the widest column(s) one col at a time (cells
    // get truncated with …), never below 1
    while widths.iter().sum::<usize>() > available {
        let idx = widths
            .iter()
            .enumerate()
            .filter(|(_, w)| **w > 1)
            .max_by_key(|(_, w)| *w)
            .map(|(i, _)| i);
        match idx {
            Some(i) => widths[i] -= 1,
            None => break,
        }
    }

    let mut out: Vec<Line<'static>> = Vec::new();
    out.push(table_border("┌", "┬", "┐", &widths, dim));
    out.push(table_row(header, &widths, aligns, dim, true));
    out.push(table_border("├", "┼", "┤", &widths, dim));
    for r in rows {
        out.push(table_row(r, &widths, aligns, dim, false));
    }
    out.push(table_border("└", "┴", "┘", &widths, dim));
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    fn plain(lines: &[Line<'static>]) -> Vec<String> {
        lines
            .iter()
            .map(|l| l.spans.iter().map(|s| s.content.as_ref()).collect())
            .collect()
    }

    #[test]
    fn renders_a_simple_table() {
        let text = "| name | val |\n| --- | --- |\n| a | 1 |\n| bbb | 2 |\n";
        let out = plain(&render(text, 40));
        // column widths = widest cell ("name"=4, "val"=3); borders span
        // w+2 to line up with the padded cells
        assert_eq!(out[0], "┌──────┬─────┐");
        assert_eq!(out[1], "│ name │ val │");
        assert_eq!(out[2], "├──────┼─────┤");
        assert_eq!(out[3], "│ a    │ 1   │");
        assert_eq!(out[4], "│ bbb  │ 2   │");
        assert_eq!(out[5], "└──────┴─────┘");
        let w0 = UnicodeWidthStr::width(out[0].as_str());
        for l in &out {
            if l.is_empty() {
                continue;
            } // trailing "" from the final \n
            assert_eq!(UnicodeWidthStr::width(l.as_str()), w0);
        }
    }

    #[test]
    fn non_table_pipes_pass_through() {
        // no separator row → plain text, one pipe per line
        let text = "a | b\nc | d\n";
        let out = plain(&render(text, 40));
        assert_eq!(out, vec!["a | b", "c | d", ""]);
        assert!(!out[0].contains('│'));
    }

    #[test]
    fn short_rows_are_padded_and_code_spans_survive() {
        let text = "| a | b |\n|---|---|\n| `x` | |\n";
        let out = plain(&render(text, 40));
        // backticks don't inflate the column (width = displayed text);
        // col2 is empty → width 1; borders span w+2
        assert_eq!(out[0], "┌───┬───┐");
        assert_eq!(out[3], "│ x │   │");
    }

    #[test]
    fn narrow_terminal_truncates_widest_column() {
        let text = "| longcol | x |\n| --- | --- |\n| abcdefgh | 1 |\n";
        let out = plain(&render(text, 12));
        // fixed = 3*2+1 = 7, available = 5 → both columns shrink to 2
        for l in &out {
            assert!(UnicodeWidthStr::width(l.as_str()) <= 12, "{l:?}");
        }
        let joined = out.join("\n");
        assert!(joined.contains('…'), "widest cell should be ellipsized");
    }

    #[test]
    fn alignment_is_applied() {
        let text = "| h |\n| :---: |\n| ab |\n";
        let out = plain(&render(text, 20));
        // column width 2 (tight): interior is w+2 = 4 wide; "ab" fits
        // exactly, "h" centers left (pad 1 → content "h ")
        assert_eq!(out[3], "│ ab │");
        assert_eq!(out[1], "│ h  │");
    }

    #[test]
    fn escaped_pipe_is_literal() {
        let text = "| a | b |\n| --- | --- |\n| x \\| y | z |\n";
        let out = plain(&render(text, 40));
        assert!(out[3].contains("x | y"), "{}", out[3]);
    }

    #[test]
    fn tight_columns_match_the_model_render() {
        // hana's comparison: columns must hug the widest cell exactly
        // (no min-width padding) — the model's python render is the
        // reference shape
        let text = "| i | note                               | x       |\n\
                    |---|------------------------------------|---------|\n\
                    | 1 | hi                                 | 42      |\n\
                    | 2 | a longer note than the others by far | 7       |\n\
                    | 3 | ok                                 | 1000000 |\n";
        let out = plain(&render(text, 80));
        assert_eq!(
            out[0],
            "┌───┬──────────────────────────────────────┬─────────┐"
        );
        assert_eq!(
            out[1],
            "│ i │ note                                 │ x       │"
        );
        assert_eq!(
            out[4],
            "│ 2 │ a longer note than the others by far │ 7       │"
        );
        // every line the same display width (emoji-safe: widths via unicode_width)
        let w0 = UnicodeWidthStr::width(out[0].as_str());
        for l in &out {
            if l.is_empty() {
                continue;
            } // trailing "" from the final \n
            assert_eq!(UnicodeWidthStr::width(l.as_str()), w0, "ragged: {l:?}");
        }
    }

    #[test]
    fn code_fences_terminate() {
        // regression: the while-loop conversion left a bare `continue`
        // in the fence branch → infinite loop on every ``` line (the
        // "1GB/s leak + empty transcript" bug)
        let text = "before\n```\ncode line\n```\nafter\n";
        let out = plain(&render(text, 40));
        assert_eq!(out, vec!["before", "```", "code line", "```", "after", ""]);
    }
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
        Some((
            line[..indent_len].to_string(),
            b.to_string(),
            rest.trim_start(),
        ))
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
