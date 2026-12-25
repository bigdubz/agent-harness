//! Width-aware word wrapping for styled lines.

use ratatui::text::{Line, Span};
use unicode_width::UnicodeWidthStr;

/// Word-wrap styled spans into lines no wider than `width`. Words keep
/// their style; long words are hard-broken. Leading/trailing spaces at
/// wrap points are dropped.
pub fn wrap_spans(spans: Vec<Span<'static>>, width: usize) -> Vec<Line<'static>> {
    if width == 0 || spans.is_empty() {
        return vec![Line::from(spans)];
    }
    // tokenize: (span, display_width, is_space)
    let mut toks: Vec<(Span, usize, bool)> = Vec::new();
    for s in spans {
        if s.content.is_empty() {
            continue;
        }
        let mut cur = String::new();
        let flush = |cur: &mut String, toks: &mut Vec<(Span, usize, bool)>| {
            if !cur.is_empty() {
                let w = UnicodeWidthStr::width(cur.as_str());
                toks.push((Span::styled(std::mem::take(cur), s.style.clone()), w, false));
            }
        };
        for ch in s.content.chars() {
            if ch.is_whitespace() {
                flush(&mut cur, &mut toks);
                toks.push((
                    Span::styled(" ".to_string(), s.style.clone()),
                    1,
                    true,
                ));
            } else {
                cur.push(ch);
            }
        }
        flush(&mut cur, &mut toks);
    }

    let mut out: Vec<Line<'static>> = Vec::new();
    let mut cur_spans: Vec<Span<'static>> = Vec::new();
    let mut cur_w = 0usize;
    for (span, w, is_space) in toks {
        if is_space {
            if cur_w == 0 || cur_w + w > width {
                continue; // leading space, or it would overfill the line
            }
            cur_w += w;
            cur_spans.push(span);
        } else if w > width {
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
                out.push(Line::from(vec![Span::styled(piece.clone(), span.style.clone())]));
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

