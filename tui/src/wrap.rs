//! Width-aware word wrapping for styled lines.

use ratatui::text::{Line, Span};
use unicode_width::UnicodeWidthStr;

/// Word-wrap styled spans into lines no wider than `width`. Words keep
/// their style; long words are hard-broken. `\n` breaks the line (code
/// blocks, tool output, thinking all keep their line structure); spaces
/// at the start of a line are kept (indentation), spaces at soft-wrap
/// points are still dropped.
pub fn wrap_spans(spans: Vec<Span<'static>>, width: usize) -> Vec<Line<'static>> {
    if width == 0 || spans.is_empty() {
        return vec![Line::from(spans)];
    }
    // tokenize: (span, display_width, kind) — 0 = word, 1 = space, 2 = newline
    let mut toks: Vec<(Span, usize, u8)> = Vec::new();
    for s in spans {
        if s.content.is_empty() {
            continue;
        }
        let mut cur = String::new();
        let flush = |cur: &mut String, toks: &mut Vec<(Span, usize, u8)>| {
            if !cur.is_empty() {
                let w = UnicodeWidthStr::width(cur.as_str());
                toks.push((Span::styled(std::mem::take(cur), s.style.clone()), w, 0));
            }
        };
        for ch in s.content.chars() {
            if ch == '\n' {
                flush(&mut cur, &mut toks);
                toks.push((Span::raw("\n".to_string()), 0, 2));
            } else if ch.is_whitespace() {
                flush(&mut cur, &mut toks);
                toks.push((Span::styled(" ".to_string(), s.style.clone()), 1, 1));
            } else {
                cur.push(ch);
            }
        }
        flush(&mut cur, &mut toks);
    }

    let mut out: Vec<Line<'static>> = Vec::new();
    let mut cur_spans: Vec<Span<'static>> = Vec::new();
    let mut cur_w = 0usize;
    // true at the start of a line: spaces there are indentation and stay
    let mut line_start = true;
    for (span, w, kind) in toks {
        match kind {
            // hard newline: break the line. Blank lines (consecutive
            // newlines) push an empty Line; a leading/trailing newline
            // around all content is dropped so blocks don't gain stray
            // blank rows.
            2 => {
                if !cur_spans.is_empty() {
                    out.push(Line::from(std::mem::take(&mut cur_spans)));
                    cur_w = 0;
                    line_start = true;
                } else if !out.is_empty() {
                    out.push(Line::from(Vec::new()));
                }
            }
            1 => {
                if (cur_w == 0 && !line_start) || cur_w + w > width {
                    continue; // space at a soft-wrap point, or overfill
                }
                cur_w += w;
                cur_spans.push(span);
                line_start = false;
            }
            _ => {
                if w > width {
                    // hard-break a word longer than the line
                    if cur_w > 0 {
                        out.push(Line::from(std::mem::take(&mut cur_spans)));
                        cur_w = 0;
                    }
                    let mut start = 0;
                    let chars: Vec<char> = span.content.chars().collect();
                    while start < chars.len() {
                        let mut take = 0;
                        let mut width_sum = 0;
                        while start + take < chars.len() && width_sum < width {
                            let cw = unicode_width::UnicodeWidthChar::width(chars[start + take])
                                .unwrap_or(0);
                            if width_sum + cw > width && take > 0 {
                                break;
                            }
                            width_sum += cw;
                            take += 1;
                        }
                        let piece: String = chars[start..start + take].iter().collect();
                        out.push(Line::from(vec![Span::styled(
                            piece.clone(),
                            span.style.clone(),
                        )]));
                        start += take;
                    }
                } else if cur_w + w > width {
                    out.push(Line::from(std::mem::take(&mut cur_spans)));
                    cur_w = w;
                    cur_spans.push(span);
                } else {
                    cur_w += w;
                    cur_spans.push(span);
                }
            }
        }
    }
    if !cur_spans.is_empty() || out.is_empty() {
        out.push(Line::from(cur_spans));
    }
    out
}

/// Hard-wrap plain text at `width` (char-boundary safe). Used by the
/// composer, where word wrapping would fight the cursor math.
pub fn hard_wrap(text: &str, width: usize) -> Vec<String> {
    if width == 0 {
        return vec![text.to_string()];
    }
    let mut out: Vec<String> = Vec::new();
    for line in text.split('\n') {
        if line.is_empty() {
            out.push(String::new());
            continue;
        }
        let chars: Vec<char> = line.chars().collect();
        let mut start = 0;
        while start < chars.len() {
            let mut take = 0;
            let mut width_sum = 0;
            while start + take < chars.len() {
                let cw = unicode_width::UnicodeWidthChar::width(chars[start + take]).unwrap_or(0);
                if width_sum + cw > width && take > 0 {
                    break;
                }
                width_sum += cw;
                take += 1;
            }
            out.push(chars[start..start + take].iter().collect());
            start += take;
        }
    }
    out
}

/// Truncate a string to `max` display columns, adding an ellipsis.
pub fn truncate(s: &str, max: usize) -> String {
    if UnicodeWidthStr::width(s) <= max {
        return s.to_string();
    }
    let mut out = String::new();
    let mut w = 0;
    for ch in s.chars() {
        let cw = unicode_width::UnicodeWidthChar::width(ch).unwrap_or(0);
        if w + cw > max.saturating_sub(1) {
            break;
        }
        out.push(ch);
        w += cw;
    }
    out.push('…');
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    fn plain(text: &str) -> Vec<String> {
        wrap_spans(vec![Span::raw(text.to_string())], 40)
            .into_iter()
            .map(|l| {
                l.spans
                    .iter()
                    .map(|s| s.content.as_ref())
                    .collect::<String>()
            })
            .collect()
    }

    #[test]
    fn newlines_break_lines() {
        assert_eq!(plain("a\nb\nc"), vec!["a", "b", "c"]);
    }

    #[test]
    fn indentation_survives() {
        let out = plain("def f():\n    if x:\n        return 1\n");
        assert_eq!(out, vec!["def f():", "    if x:", "        return 1"]);
    }

    #[test]
    fn blank_lines_between() {
        assert_eq!(plain("a\n\nb"), vec!["a", "", "b"]);
    }

    #[test]
    fn prose_wraps_as_before() {
        let long = "word ".repeat(15);
        let out = plain(&long);
        assert!(out.len() > 1);
        for l in &out {
            assert!(UnicodeWidthStr::width(l.as_str()) <= 40);
        }
    }

    #[test]
    fn no_stray_blank_from_outer_newlines() {
        assert_eq!(plain("\na\n"), vec!["a"]);
    }
}
