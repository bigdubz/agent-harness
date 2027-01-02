//! Application state: the transcript, the composer, and everything that
//! moves backend events into them.

use crate::backend::{Backend, Event};

/// One tool call inside a (possibly bundled) tool group.
pub struct ToolCall {
    pub args: String,
    pub result: Option<String>,
    /// cancelled without a result (turn ended mid-call); it will never
    /// receive one, so later results don't get misattributed to it
    pub closed: bool,
    /// stream index from the backend, for attributing interleaved
    /// parallel-call arg deltas; None = unknown (FIFO fallback)
    pub idx: Option<usize>,
    /// wall time of this call (seconds), shown summed on the group's
    /// header; includes any confirm wait
    pub elapsed: Option<f64>,
}

pub enum ItemKind {
    /// dim bracketed status line: "[resumed chat ...]"
    Status(String),
    User(String),
    /// `elapsed` = the response's total-time stamp (seconds), set when
    /// the response finishes; rendered bottom-right, persists on resume
    Assistant {
        text: String,
        elapsed: Option<f64>,
    },
    /// `elapsed` = how long the thinking took (seconds), set when the
    /// phase leaves thinking; shown as "thought for Xs"
    Thinking {
        text: String,
        expanded: bool,
        done: bool,
        elapsed: Option<f64>,
    },
    /// Back-to-back calls of the same tool bundle into one group
    /// ("ran 5 commands"); `done` = no call is open anymore.
    Tool {
        name: String,
        calls: Vec<ToolCall>,
        expanded: bool,
        done: bool,
    },
    /// Parent block grouping every subtask (Thinking/Tool items) that
    /// runs between two responses under one collapsible header. The
    /// children are the flat items that FOLLOW it in `items` — hidden
    /// while `!expanded`. Collapsed: the header shows the live task
    /// ("running a command", "thinking…") or, once done, "N steps · Xs".
    Work {
        expanded: bool,
    },
}

pub struct Item {
    pub kind: ItemKind,
}

#[derive(PartialEq, Clone, Copy)]
pub enum ComposerMode {
    Chat,
    Confirm(u64),
    Ask(u64),
}

/// The slash-command palette. Adding a command = one line here + a
/// `cmd` branch in jsonchat.py (the tui sends {"cmd": name, ...}).
/// (name, description, needs_args)
pub const SLASH_COMMANDS: &[(&str, &str, bool)] = &[
    ("root", "move the sandbox write root", true),
    ("clear", "clear the transcript", false),
];

pub struct App {
    pub backend: Backend,
    pub items: Vec<Item>,

    // composer
    pub lines: Vec<String>,
    pub cl: usize,
    pub cc: usize,
    pub mode: ComposerMode,
    pub confirm_info: Option<String>,
    pub ask_info: Option<String>,

    // ui state
    pub focus_transcript: bool,
    pub selected: usize,
    /// consecutive edge-scrolls (j/k with no block to select) — drives
    /// the 1/2/4/8-line ramp; reset whenever the arrow moves
    pub edge_streak: usize,
    pub scroll: usize,
    pub follow: bool,
    pub busy: bool,
    pub phase: Option<String>,
    pub progress: Option<String>,
    pub ctx: Option<(u64, u64)>,
    pub chat_name: String,
    /// true in a -t chat: ctrl+s becomes available (saves as temp_chat_NNN)
    pub temporary: bool,
    /// last turn's "pp: … | tg: …" line, shown in the footer
    pub last_stats: Option<String>,
    pub done: bool,
    pub quit_sent: bool,
    // cached from the last render, used by scroll/selection math
    pub total_lines: usize,
    pub view_h: usize,
    pub view_w: usize,
    /// frame counter for the spinner animation
    pub tick: u64,
    /// slash-command palette state (see SLASH_COMMANDS + slash_sync)
    pub slash_sel: usize,
    pub slash_dismissed: bool,
    pub slash_prefix: String,
    /// +/- expand staging: 0 = nothing, 1 = all parents open,
    /// 2 = parents + every child open. + walks 0→1→2, - walks 2→1→0.
    pub expand_stage: u8,
}

/// Index of the LAST subtask child of the Work header at `idx`
/// (children = the consecutive Thinking/Tool items following it).
fn last_kid(items: &[Item], idx: usize) -> Option<usize> {
    let mut end = idx;
    while end + 1 < items.len()
        && matches!(
            items[end + 1].kind,
            ItemKind::Thinking { .. } | ItemKind::Tool { .. }
        )
    {
        end += 1;
    }
    if end > idx {
        Some(end)
    } else {
        None
    }
}

fn byte_idx(line: &str, cc: usize) -> usize {
    line.char_indices()
        .nth(cc)
        .map(|(i, _)| i)
        .unwrap_or(line.len())
}

impl App {
    pub fn new(backend: Backend) -> App {
        App {
            backend,
            items: Vec::new(),
            lines: vec![String::new()],
            cl: 0,
            cc: 0,
            mode: ComposerMode::Chat,
            confirm_info: None,
            ask_info: None,
            focus_transcript: false,
            selected: 0,
            edge_streak: 0,
            scroll: 0,
            follow: true,
            busy: false,
            phase: None,
            progress: None,
            ctx: None,
            chat_name: String::new(),
            temporary: false,
            last_stats: None,
            done: false,
            quit_sent: false,
            total_lines: 0,
            view_h: 0,
            view_w: 80,
            tick: 0,
            slash_sel: 0,
            slash_dismissed: false,
            slash_prefix: String::new(),
            expand_stage: 0,
        }
    }

    // --- transcript ---

    fn push(&mut self, item: Item) {
        self.items.push(item);
        self.clamp_selection();
    }

    /// Push a subtask block (thinking/tool) under the current Work
    /// group, creating the group header when the last item isn't part
    /// of a group yet (i.e. right after a user message / response /
    /// status line). Children are the items that follow the header in
    /// the flat `items` list; render + navigation hide them while the
    /// header is collapsed.
    fn push_subtask(&mut self, item: Item) {
        let in_group = matches!(
            self.items.last().map(|i| &i.kind),
            Some(ItemKind::Work { .. })
                | Some(ItemKind::Thinking { .. })
                | Some(ItemKind::Tool { .. })
        );
        if !in_group {
            self.items.push(Item {
                kind: ItemKind::Work { expanded: false },
            });
        }
        self.items.push(item);
        self.clamp_selection();
    }

    fn clamp_selection(&mut self) {
        if self.items.is_empty() {
            self.selected = 0;
        } else if self.selected >= self.items.len() {
            self.selected = self.items.len() - 1;
        }
    }

    /// Items you can actually expand/collapse — k/j navigation and
    /// enter only make sense on these. Children of a collapsed group
    /// are toggable in kind but hidden; the `hidden` mask filters
    /// them out of navigation (see render::hidden_mask).
    fn is_toggleable(item: &Item) -> bool {
        matches!(
            item.kind,
            ItemKind::Work { .. } | ItemKind::Thinking { .. } | ItemKind::Tool { .. }
        )
    }

    /// Move selection to the previous toggleable item (k). When the
    /// arrow is already on the topmost one, scroll up instead — the
    /// arrow stays parked and the view keeps moving (vim-style), with
    /// a 1/2/4/8-line ramp the longer the edge-scroll streak runs.
    pub fn select_prev(&mut self) {
        let hidden = crate::render::hidden_mask(&self.items);
        if let Some(i) = (0..self.selected)
            .rev()
            .find(|i| !hidden[*i] && Self::is_toggleable(&self.items[*i]))
        {
            self.selected = i;
            self.edge_streak = 0;
            self.reveal_selected();
        } else {
            self.scroll_by(-((1usize << self.edge_streak.min(3)) as isize));
            self.edge_streak += 1;
        }
    }

    /// Move selection to the next toggleable item (j). Mirror of
    /// select_prev: stuck at the bottom → scroll down instead.
    pub fn select_next(&mut self) {
        let hidden = crate::render::hidden_mask(&self.items);
        if let Some(i) = (self.selected + 1..self.items.len())
            .find(|i| !hidden[*i] && Self::is_toggleable(&self.items[*i]))
        {
            self.selected = i;
            self.edge_streak = 0;
            self.reveal_selected();
        } else {
            self.scroll_by((1usize << self.edge_streak.min(3)) as isize);
            self.edge_streak += 1;
        }
    }

    pub fn toggle_selected(&mut self) {
        let Some(item) = self.items.get(self.selected) else {
            return;
        };
        let open_group = matches!(item.kind, ItemKind::Work { expanded: false });
        match &mut self.items[self.selected].kind {
            ItemKind::Work { expanded } => *expanded = !*expanded,
            ItemKind::Thinking { expanded, .. } => *expanded = !*expanded,
            ItemKind::Tool { expanded, .. } => *expanded = !*expanded,
            _ => {}
        }
        // opening a group also expands its LAST subtask (what the
        // model is doing right now); earlier children keep whatever
        // state they had
        if open_group {
            if let Some(last) = last_kid(&self.items, self.selected) {
                if let Some(item) = self.items.get_mut(last) {
                    match &mut item.kind {
                        ItemKind::Thinking { expanded, .. }
                        | ItemKind::Tool { expanded, .. } => *expanded = true,
                        _ => {}
                    }
                }
            }
        }
    }

    /// +/- staging (hana's spec): + walks 0→1 (open all group
    /// headers) →2 (open every child too); - walks the same path
    /// back down. Pressing past either end is a no-op.
    pub fn expand_all(&mut self, expand: bool) {
        if expand {
            match self.expand_stage {
                0 => {
                    for item in &mut self.items {
                        if let ItemKind::Work { expanded } = &mut item.kind {
                            *expanded = true;
                        }
                    }
                    self.expand_stage = 1;
                }
                1 => {
                    for item in &mut self.items {
                        match &mut item.kind {
                            ItemKind::Thinking { expanded, .. }
                            | ItemKind::Tool { expanded, .. } => *expanded = true,
                            _ => {}
                        }
                    }
                    self.expand_stage = 2;
                }
                _ => {}
            }
        } else {
            match self.expand_stage {
                2 => {
                    for item in &mut self.items {
                        match &mut item.kind {
                            ItemKind::Thinking { expanded, .. }
                            | ItemKind::Tool { expanded, .. } => *expanded = false,
                            _ => {}
                        }
                    }
                    self.expand_stage = 1;
                }
                1 => {
                    for item in &mut self.items {
                        if let ItemKind::Work { expanded } = &mut item.kind {
                            *expanded = false;
                        }
                    }
                    self.expand_stage = 0;
                }
                _ => {}
            }
        }
    }

    // --- scrolling ---

    pub fn max_scroll(&self) -> usize {
        self.total_lines.saturating_sub(self.view_h)
    }

    pub fn scroll_by(&mut self, delta: isize) {
        let max = self.max_scroll() as isize;
        let next = (self.scroll as isize + delta).clamp(0, max);
        self.scroll = next as usize;
        self.follow = self.scroll >= self.max_scroll();
    }

    pub fn scroll_to(&mut self, top: bool) {
        self.scroll = if top { 0 } else { self.max_scroll() };
        self.follow = !top;
    }

    /// Keep the selected item visible after up/down navigation.
    pub fn reveal_selected(&mut self) {
        let width = self.view_w;
        let hidden = crate::render::hidden_mask(&self.items);
        let mut line = 0usize;
        for idx in 0..self.items.len() {
            if idx == self.selected {
                break;
            }
            // item_height already includes the block's pad rows
            line += crate::render::item_height_at(&self.items, idx, &hidden, width);
        }
        let h = self.view_h.max(1);
        // NOTE: `line` is the selected block's pad-above row; its
        // content starts one row below. down-scrolling pins the whole
        // block's bottom to the viewport bottom (the mirror of the
        // top-pin above) so the marker never lands below the edge;
        // blocks taller than the viewport pin their content top instead.
        let h_item =
            crate::render::item_height_at(&self.items, self.selected, &hidden, width);
        if line < self.scroll {
            self.scroll = line;
        } else if line + h_item > self.scroll + h {
            self.scroll = if h_item > h {
                line + 1
            } else {
                line + h_item - h
            };
        }
        self.follow = self.scroll >= self.max_scroll();
    }

    // --- backend commands ---

    pub fn request_quit(&mut self) {
        if self.quit_sent {
            return;
        }
        self.quit_sent = true;
        self.backend.send(serde_json::json!({"cmd": "quit"}));
    }

    pub fn interrupt(&mut self) {
        self.backend.send(serde_json::json!({"cmd": "interrupt"}));
    }

    /// ctrl+s in a -t chat: save it as temp_chat_NNN (repeatable; the
    /// backend refreshes the same file)
    pub fn request_save(&mut self) {
        self.backend.send(serde_json::json!({"cmd": "save"}));
    }

    pub fn submit(&mut self) {
        let text = self.composer_text();
        match self.mode {
            ComposerMode::Chat => {
                // slash palette first: Enter on the selection completes an
                // arg-taking command or runs an argless one
                self.slash_sync();
                if self.slash_open() {
                    let m = self.slash_matches();
                    let (name, _, needs_args) = m[self.slash_sel.min(m.len() - 1)];
                    if needs_args {
                        let filled = format!("/{name} ");
                        self.lines = vec![filled.clone()];
                        self.cl = 0;
                        self.cc = filled.chars().count();
                        self.slash_prefix = String::new();
                    } else {
                        self.slash_run(name);
                        self.clear_composer();
                    }
                    return;
                }
                let text = self.composer_text();
                let trimmed = text.trim();
                if trimmed.is_empty() {
                    self.clear_composer();
                    return;
                }
                // /root <path>: move the sandbox write root (slash command,
                // never reaches the model — the status line announces it)
                if trimmed == "/root"
                    || (trimmed.starts_with("/root")
                        && trimmed.as_bytes()[5].is_ascii_whitespace())
                {
                    let path = trimmed.strip_prefix("/root").unwrap().trim();
                    self.backend
                        .send(serde_json::json!({"cmd": "root", "path": path}));
                    self.clear_composer();
                    return;
                }
                self.backend
                    .send(serde_json::json!({"cmd": "send", "text": text}));
                self.clear_composer();
            }
            ComposerMode::Confirm(id) => {
                self.backend
                    .send(serde_json::json!({"cmd": "confirm", "id": id, "answer": text}));
                self.mode = ComposerMode::Chat;
                self.confirm_info = None;
                self.clear_composer();
            }
            ComposerMode::Ask(id) => {
                self.backend
                    .send(serde_json::json!({"cmd": "answer", "id": id, "text": text}));
                self.mode = ComposerMode::Chat;
                self.ask_info = None;
                self.clear_composer();
            }
        }
    }

    // --- composer editing ---

    pub fn composer_text(&self) -> String {
        self.lines.join("\n")
    }

    pub fn clear_composer(&mut self) {
        self.lines = vec![String::new()];
        self.cl = 0;
        self.cc = 0;
    }

    // --- slash commands ---

    /// Keep slash_sel/dismissed coherent with the word being typed: any
    /// change to the first word resets the selection and un-dismisses.
    pub fn slash_sync(&mut self) {
        let t = self.composer_text();
        let word = if t.starts_with('/') {
            t.to_string()
        } else {
            String::new()
        };
        if word != self.slash_prefix {
            self.slash_prefix = word;
            self.slash_dismissed = false;
            self.slash_sel = 0;
        }
    }

    /// Commands matching the slash word currently being typed. The box
    /// only exists while the first word is incomplete (no whitespace
    /// typed yet) and the composer is in Chat mode.
    pub fn slash_matches(&self) -> Vec<(&'static str, &'static str, bool)> {
        let t = self.composer_text();
        if self.mode != ComposerMode::Chat {
            return Vec::new();
        }
        if !t.starts_with('/') || t.chars().any(|c| c.is_whitespace()) {
            return Vec::new();
        }
        let q = t[1..].to_lowercase();
        SLASH_COMMANDS
            .iter()
            .copied()
            .filter(|(name, _, _)| q.is_empty() || name.starts_with(&q))
            .collect()
    }

    pub fn slash_open(&self) -> bool {
        !self.slash_dismissed && !self.slash_matches().is_empty()
    }

    pub fn slash_cycle(&mut self) {
        let n = self.slash_matches().len();
        if n > 0 {
            self.slash_sel = (self.slash_sel + 1) % n;
        }
    }

    /// Run an argless command. Arg-taking ones are completed into the
    /// composer by submit() instead.
    fn slash_run(&mut self, name: &str) {
        match name {
            "clear" => {
                self.items.clear();
                self.selected = 0;
                self.scroll = 0;
                self.follow = true;
            }
            _ => {}
        }
    }

    pub fn insert_str(&mut self, s: &str) {
        let parts: Vec<&str> = s.split('\n').collect();
        if parts.len() == 1 {
            let line = &mut self.lines[self.cl];
            let idx = byte_idx(line, self.cc);
            line.insert_str(idx, parts[0]);
            self.cc += parts[0].chars().count();
            return;
        }
        // multi-line insert (paste): split the current line at the cursor
        let cur = self.lines[self.cl].clone();
        let bi = byte_idx(&cur, self.cc);
        let (head, tail) = cur.split_at(bi);
        let mut new_lines = vec![format!("{head}{}", parts[0])];
        for p in &parts[1..parts.len() - 1] {
            new_lines.push((*p).to_string());
        }
        let last = parts[parts.len() - 1];
        new_lines.push(format!("{last}{tail}"));
        self.lines.splice(self.cl..self.cl + 1, new_lines);
        self.cl += parts.len() - 1;
        self.cc = last.chars().count();
    }

    pub fn newline(&mut self) {
        let cur = std::mem::take(&mut self.lines[self.cl]);
        let bi = byte_idx(&cur, self.cc);
        let (head, tail) = cur.split_at(bi);
        self.lines[self.cl] = head.to_string();
        self.lines.insert(self.cl + 1, tail.to_string());
        self.cl += 1;
        self.cc = 0;
    }

    pub fn backspace(&mut self) {
        if self.cc > 0 {
            let line = &mut self.lines[self.cl];
            let bi = byte_idx(line, self.cc);
            let prev = line[..bi]
                .char_indices()
                .next_back()
                .map(|(i, _)| i)
                .unwrap_or(0);
            line.replace_range(prev..bi, "");
            self.cc -= 1;
        } else if self.cl > 0 {
            self.cl -= 1;
            self.cc = self.lines[self.cl].chars().count();
            let next = self.lines.remove(self.cl + 1);
            self.lines[self.cl].push_str(&next);
        }
    }

    pub fn delete_forward(&mut self) {
        let line = self.lines[self.cl].clone();
        if self.cc < line.chars().count() {
            let bi = byte_idx(&line, self.cc);
            let (_, c) = line[bi..].char_indices().next().expect("cc < len");
            self.lines[self.cl].replace_range(bi..bi + c.len_utf8(), "");
        } else if self.cl + 1 < self.lines.len() {
            let next = self.lines.remove(self.cl + 1);
            self.lines[self.cl].push_str(&next);
        }
    }

    fn line_len(&self) -> usize {
        self.lines[self.cl].chars().count()
    }

    pub fn move_left(&mut self) {
        if self.cc > 0 {
            self.cc -= 1;
        } else if self.cl > 0 {
            self.cl -= 1;
            self.cc = self.line_len();
        }
    }

    pub fn move_right(&mut self) {
        if self.cc < self.line_len() {
            self.cc += 1;
        } else if self.cl + 1 < self.lines.len() {
            self.cl += 1;
            self.cc = 0;
        }
    }

    pub fn move_up(&mut self) {
        if self.cl > 0 {
            self.cl -= 1;
            self.cc = self.cc.min(self.line_len());
        }
    }

    pub fn move_down(&mut self) {
        if self.cl + 1 < self.lines.len() {
            self.cl += 1;
            self.cc = self.cc.min(self.line_len());
        }
    }

    /// The bottommost toggleable item that intersects the current
    /// viewport — where the tab arrow lands (the rule: tab points at
    /// whatever you're looking at, not a remembered selection).
    fn bottom_visible_toggleable(&self) -> Option<usize> {
        let width = self.view_w;
        let h = self.view_h.max(1);
        let hidden = crate::render::hidden_mask(&self.items);
        let mut line = 0usize;
        let mut found: Option<usize> = None;
        for idx in 0..self.items.len() {
            if hidden[idx] {
                continue;
            }
            let top = line;
            line += crate::render::item_height_at(&self.items, idx, &hidden, width);
            if top < self.scroll + h
                && line > self.scroll
                && Self::is_toggleable(&self.items[idx])
            {
                found = Some(idx);
            }
        }
        found
    }

    pub fn toggle_focus(&mut self) {
        self.focus_transcript = !self.focus_transcript;
        if self.focus_transcript {
            self.clamp_selection();
            // every focus lands on the last toggleable item visible in
            // the viewport (falls back to the current selection when the
            // view shows no toggleable item at all)
            if let Some(i) = self.bottom_visible_toggleable() {
                self.selected = i;
            }
            // snap the selection onto a toggleable item if it sits on
            // one (or on a child hidden inside a collapsed group)
            let hidden = crate::render::hidden_mask(&self.items);
            let snapped = self
                .items
                .get(self.selected)
                .map(|it| hidden.get(self.selected).copied().unwrap_or(false)
                    || !Self::is_toggleable(it));
            if snapped == Some(true) {
                let target = (self.selected..self.items.len())
                    .chain((0..self.selected).rev())
                    .find(|i| {
                        !hidden.get(*i).copied().unwrap_or(false)
                            && Self::is_toggleable(&self.items[*i])
                    });
                if let Some(t) = target {
                    self.selected = t;
                }
            }
            self.reveal_selected();
        }
    }

    // --- backend events ---

    pub fn apply(&mut self, ev: Event) {
        match ev {
            Event::Hello {
                chat_name,
                temporary,
            } => {
                self.chat_name = chat_name;
                self.temporary = temporary;
            }
            Event::Status { text } => self.push(Item {
                kind: ItemKind::Status(text),
            }),
            Event::User { text } => self.push(Item {
                kind: ItemKind::User(text),
            }),
            Event::UndoUser => {
                if matches!(self.items.last().map(|i| &i.kind), Some(ItemKind::User(_))) {
                    self.items.pop();
                    self.clamp_selection();
                }
            }
            Event::Phase { phase } => {
                if phase.is_some() {
                    self.progress = None;
                }
                // collapse a live thinking block when its phase ends
                if phase.as_deref() != Some("thinking") {
                    if let Some(it) = self.items.last_mut() {
                        if let ItemKind::Thinking { expanded, done, .. } = &mut it.kind {
                            *expanded = false;
                            *done = true;
                        }
                    }
                }
                self.phase = phase;
            }
            Event::Thinking { text } => {
                let mut opened = false;
                if let Some(it) = self.items.last_mut() {
                    if let ItemKind::Thinking {
                        text: t,
                        expanded,
                        done,
                        ..
                    } = &mut it.kind
                    {
                        if !*done {
                            t.push_str(&text);
                            *expanded = true;
                            opened = true;
                        }
                    }
                }
                if !opened {
                    self.push_subtask(Item {
                        kind: ItemKind::Thinking {
                            text,
                            expanded: true,
                            done: false,
                            elapsed: None,
                        },
                    });
                }
            }
            Event::Response { text } => {
                let mut opened = false;
                if let Some(it) = self.items.last_mut() {
                    if let ItemKind::Assistant { text: t, .. } = &mut it.kind {
                        t.push_str(&text);
                        opened = true;
                    }
                }
                if !opened {
                    self.push(Item {
                        kind: ItemKind::Assistant {
                            text,
                            elapsed: None,
                        },
                    });
                }
            }
            Event::Elapsed { seconds } => {
                // stamp the response that just finished — the last item
                // is its Assistant block at this point (also on replay)
                if let Some(it) = self.items.last_mut() {
                    if let ItemKind::Assistant { elapsed, .. } = &mut it.kind {
                        *elapsed = Some(seconds);
                    }
                }
            }
            Event::ThinkingElapsed { seconds } => {
                // the thinking block that just ended is the last item
                if let Some(it) = self.items.last_mut() {
                    if let ItemKind::Thinking { elapsed, .. } = &mut it.kind {
                        *elapsed = Some(seconds);
                    }
                }
            }
            Event::ToolElapsed { seconds } => {
                // attribute to the last call of the last group that is
                // still without a timing (sequential = completion order)
                'outer: for it in self.items.iter_mut().rev() {
                    if let ItemKind::Tool { calls, .. } = &mut it.kind {
                        for c in calls.iter_mut().rev() {
                            if c.elapsed.is_none() && !c.closed {
                                c.elapsed = Some(seconds);
                                break 'outer;
                            }
                        }
                    }
                }
            }
            Event::ToolStart { name, index } => {
                // bundle: a call of the same tool right after another one
                // joins the last group instead of starting a new item
                let mut merged = false;
                if let Some(it) = self.items.last_mut() {
                    if let ItemKind::Tool {
                        name: ln,
                        calls,
                        expanded,
                        done,
                    } = &mut it.kind
                    {
                        if ln == &name {
                            calls.push(ToolCall {
                                args: String::new(),
                                result: None,
                                closed: false,
                                idx: index,
                                elapsed: None,
                            });
                            *expanded = true;
                            *done = false;
                            merged = true;
                        }
                    }
                }
                if !merged {
                    self.push_subtask(Item {
                        kind: ItemKind::Tool {
                            name,
                            calls: vec![ToolCall {
                                args: String::new(),
                                result: None,
                                closed: false,
                                idx: index,
                                elapsed: None,
                            }],
                            expanded: true,
                            done: false,
                        },
                    });
                }
            }
            Event::ToolDelta { text, index } => {
                let mut opened = false;
                if let Some(it) = self.items.last_mut() {
                    if let ItemKind::Tool {
                        calls, done: false, ..
                    } = &mut it.kind
                    {
                        // parallel calls interleave their arg deltas, so
                        // attribute by stream index; FIFO first-open is
                        // only the fallback when the index is unknown
                        // or its call already has a result
                        let mut target = index.and_then(|i| {
                            calls
                                .iter_mut()
                                .find(|c| c.idx == Some(i) && c.result.is_none() && !c.closed)
                        });
                        if target.is_none() {
                            target = calls.iter_mut().find(|c| c.result.is_none() && !c.closed);
                        }
                        if let Some(c) = target {
                            c.args.push_str(&text);
                            opened = true;
                        }
                    }
                }
                if !opened {
                    self.push_subtask(Item {
                        kind: ItemKind::Tool {
                            name: "?".into(),
                            calls: vec![ToolCall {
                                args: text,
                                result: None,
                                closed: false,
                                idx: index,
                                elapsed: None,
                            }],
                            expanded: true,
                            done: false,
                        },
                    });
                }
            }
            // progress notes ("searching: …" etc) are hidden now — the
            // footer spinner/phase already conveys progress
            Event::ToolNote { .. } => {}
            Event::ToolResult { name, text } => {
                let mut opened = false;
                'fill: for it in self.items.iter_mut() {
                    if let ItemKind::Tool {
                        calls,
                        done,
                        expanded,
                        ..
                    } = &mut it.kind
                    {
                        for c in calls.iter_mut() {
                            if c.result.is_none() && !c.closed {
                                c.result = Some(text.clone());
                                // group is done once no call is open anymore
                                *done = calls.iter().all(|c| c.result.is_some() || c.closed);
                                *expanded = false; // codex-style: collapse on completion
                                opened = true;
                                break 'fill;
                            }
                        }
                    }
                }
                if !opened {
                    self.push_subtask(Item {
                        kind: ItemKind::Tool {
                            name,
                            calls: vec![ToolCall {
                                args: String::new(),
                                result: Some(text),
                                closed: false,
                                idx: None,
                                elapsed: None,
                            }],
                            expanded: false,
                            done: true,
                        },
                    });
                }
            }
            Event::Confirm {
                id,
                command,
                reason,
                working_dir,
                timeout,
                kind,
            } => {
                let mut banner = command;
                if !reason.is_empty() {
                    banner.push_str(&format!("  ({reason})"));
                }
                if kind != "edit_file" {
                    let wd = working_dir.unwrap_or_else(|| "current dir".into());
                    let t = timeout.unwrap_or(30);
                    banner.push_str(&format!("  [{wd} | {t}s]"));
                }
                self.mode = ComposerMode::Confirm(id);
                self.confirm_info = Some(banner);
                self.ask_info = None;
                self.clear_composer();
                // focus stays where it is: an enter mid-prompt should
                // expand/collapse the selected block, not reject
            }
            Event::AskUser { id, question } => {
                self.mode = ComposerMode::Ask(id);
                self.ask_info = Some(question);
                self.confirm_info = None;
                self.clear_composer();
            }
            Event::Resolved { id } => {
                // the prompt was answered somewhere else (discord) — drop
                // the composer back to Chat exactly like submit() would
                let pending = matches!(self.mode,
                    ComposerMode::Confirm(mid) | ComposerMode::Ask(mid) if mid == id);
                if pending {
                    self.mode = ComposerMode::Chat;
                    self.confirm_info = None;
                    self.ask_info = None;
                    self.clear_composer();
                }
            }
            Event::Progress { text } => self.progress = Some(text),
            Event::Stats { text } => self.last_stats = Some(text),
            Event::Context { used, total } => self.ctx = Some((used, total)),
            Event::TurnStart => {
                self.busy = true;
                self.progress = None;
            }
            Event::TurnEnd => {
                self.busy = false;
                self.phase = None;
                self.progress = None;
                // tools that never got a result were cancelled mid-stream
                for it in &mut self.items {
                    if let ItemKind::Tool { done, calls, .. } = &mut it.kind {
                        for c in calls.iter_mut() {
                            if c.result.is_none() {
                                c.closed = true;
                            }
                        }
                        *done = true;
                    }
                    if let ItemKind::Thinking { done, .. } = &mut it.kind {
                        *done = true;
                    }
                }
            }
            Event::Done => self.done = true,
            Event::Unknown => {}
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn test_app() -> App {
        App::new(
            Backend::spawn(&["-t".to_string()]).expect("spawn localhost.py"),
        )
    }

    fn kind_name(i: &Item) -> &'static str {
        match i.kind {
            ItemKind::Status(_) => "status",
            ItemKind::User(_) => "user",
            ItemKind::Assistant { .. } => "assistant",
            ItemKind::Thinking { .. } => "thinking",
            ItemKind::Tool { .. } => "tool",
            ItemKind::Work { .. } => "work",
        }
    }

    /// Build: user → think → tool → response → think
    fn sample_app() -> App {
        let mut app = test_app();
        app.apply(Event::User { text: "hi".into() });
        app.apply(Event::Thinking { text: "hmm".into() });
        app.apply(Event::Phase { phase: None });
        app.apply(Event::ToolStart {
            name: "run_command".into(),
            index: Some(0),
        });
        app.apply(Event::ToolDelta {
            text: "{}".into(),
            index: Some(0),
        });
        app.apply(Event::ToolResult {
            name: "run_command".into(),
            text: "ok".into(),
        });
        app.apply(Event::Response { text: "done".into() });
        app.apply(Event::Thinking { text: "more".into() });
        // close the live thinking block (phase end) so the fixture
        // ends in a fully-settled state
        app.apply(Event::Phase { phase: None });
        app
    }

    #[test]
    fn subtasks_group_under_one_work_header() {
        let app = sample_app();
        let names: Vec<_> = app.items.iter().map(kind_name).collect();
        assert_eq!(
            names,
            vec![
                "user",
                "work",
                "thinking",
                "tool",
                "assistant",
                "work",
                "thinking"
            ]
        );
    }

    #[test]
    fn collapsed_groups_hide_children() {
        let app = sample_app();
        let hidden = crate::render::hidden_mask(&app.items);
        // both groups start collapsed → all children hidden
        assert!(hidden[2] && hidden[3] && hidden[6]);
        // headers + user/assistant always visible
        assert!(!hidden[0] && !hidden[1] && !hidden[4] && !hidden[5]);
    }

    #[test]
    fn opening_a_group_expands_only_its_last_child() {
        let mut app = sample_app();
        app.selected = 1;
        app.toggle_selected();
        assert!(matches!(app.items[1].kind, ItemKind::Work { expanded: true }));
        // the tool (last child) opens; the thinking keeps its state
        assert!(matches!(
            app.items[3].kind,
            ItemKind::Tool { expanded: true, .. }
        ));
        let hidden = crate::render::hidden_mask(&app.items);
        assert!(!hidden[2] && !hidden[3]);
    }

    #[test]
    fn plus_minus_walks_the_expand_stages() {
        let mut app = sample_app();
        app.expand_all(true); // stage 1: parents open, children untouched
        assert!(matches!(app.items[1].kind, ItemKind::Work { expanded: true }));
        assert!(matches!(app.items[5].kind, ItemKind::Work { expanded: true }));
        assert!(matches!(
            app.items[6].kind,
            ItemKind::Thinking { expanded: false, .. }
        ));
        app.expand_all(true); // stage 2: children open too
        assert!(matches!(
            app.items[6].kind,
            ItemKind::Thinking { expanded: true, .. }
        ));
        app.expand_all(false); // back to stage 1
        assert!(matches!(
            app.items[6].kind,
            ItemKind::Thinking { expanded: false, .. }
        ));
        assert!(matches!(app.items[5].kind, ItemKind::Work { expanded: true }));
        app.expand_all(false); // stage 0
        assert!(matches!(app.items[5].kind, ItemKind::Work { expanded: false }));
    }

    #[test]
    fn navigation_skips_hidden_children() {
        let mut app = sample_app();
        app.selected = 0;
        app.select_next(); // user → first group header
        assert_eq!(app.selected, 1);
        app.select_next(); // collapsed children skipped → second header
        assert_eq!(app.selected, 5);
    }
}
