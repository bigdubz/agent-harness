//! Child-process plumbing: spawn `localhost.py --json-events`, parse its
//! stdout into Events, forward commands on its stdin.

use serde::Deserialize;
use std::io::{BufRead, BufReader, Write};
use std::process::{Child, Command, Stdio};
use std::sync::mpsc::{self, Receiver};

#[derive(Debug, Clone, Deserialize)]
#[serde(tag = "type", rename_all = "snake_case")]
pub enum Event {
    Hello {
        chat_name: String,
        /// -t chat: ctrl+s saves it as temp_chat_NNN instead of vanishing
        #[serde(default)]
        temporary: bool,
    },
    Status {
        text: String,
    },
    User {
        text: String,
    },
    UndoUser,
    Phase {
        phase: Option<String>,
    },
    Thinking {
        text: String,
    },
    Response {
        text: String,
    },
    ToolStart {
        name: String,
        /// index of the tool call within the turn; parallel calls
        /// interleave their arg deltas, so attribution needs this
        #[serde(default)]
        index: Option<usize>,
    },
    ToolDelta {
        text: String,
        #[serde(default)]
        index: Option<usize>,
    },
    /// progress note — currently hidden, the text is deliberately dropped
    ToolNote,
    ToolResult {
        name: String,
        text: String,
    },
    Confirm {
        id: u64,
        command: String,
        reason: String,
        working_dir: Option<String>,
        #[serde(default)]
        timeout: Option<u64>,
        /// "run_command" (default) or "edit_file" (sandbox write prompt)
        #[serde(default)]
        kind: String,
    },
    AskUser {
        id: u64,
        question: String,
    },
    /// guard/ask prompt got answered outside the tui (discord reply to
    /// the prompt ping) — composer reverts to Chat
    Resolved {
        id: u64,
    },
    Progress {
        text: String,
    },
    /// total time a response took — stamped bottom-right of it
    Elapsed {
        seconds: f64,
    },
    /// how long the thinking block took — "thought for Xs"
    ThinkingElapsed {
        seconds: f64,
    },
    /// wall time of one tool call (includes any confirm wait) — summed
    /// onto its group's header
    ToolElapsed {
        seconds: f64,
    },
    Stats {
        text: String,
    },
    Context {
        used: u64,
        total: u64,
    },
    TurnStart,
    TurnEnd,
    Done,
    #[serde(other)]
    Unknown,
}

/// repo root = .../agent-harness (exe lives at tui/target/release/chatui),
/// with a $HOME fallback if the binary was installed elsewhere.
fn repo_root() -> std::path::PathBuf {
    if let Ok(exe) = std::env::current_exe() {
        let mut p = exe.canonicalize().unwrap_or(exe);
        for _ in 0..4 {
            p = p.parent().map(|x| x.to_path_buf()).unwrap_or(p);
        }
        if p.join("localhost.py").exists() {
            return p;
        }
    }
    if let Ok(home) = std::env::var("HOME").or_else(|_| std::env::var("USERPROFILE")) {
        let p = std::path::PathBuf::from(home).join("Documents/repos/agent-harness");
        if p.join("localhost.py").exists() {
            return p;
        }
    }
    std::path::Path::new(".").to_path_buf()
}

pub struct Backend {
    stdin: std::process::ChildStdin,
    child: Child,
    pub rx: Receiver<Event>,
}

impl Backend {
    pub fn spawn(args: &[String]) -> std::io::Result<Backend> {
        let repo = repo_root();
        #[cfg(windows)]
        let python = repo.join(".venv").join("Scripts").join("python.exe");
        #[cfg(not(windows))]
        let python = repo.join(".venv/bin/python");
        let mut cmd = Command::new(python);
        cmd.arg(repo.join("localhost.py"))
            .arg("--json-events");
        // NOTE: no .current_dir(&repo) — the child must inherit the tui's
        // own cwd, which is the sandbox write root (chatui's launch dir).
        // imports are safe from any cwd: the script path anchors sys.path
        for a in args {
            cmd.arg(a);
        }
        // utf-8 pipes on windows (default is the locale codepage, which
        // chokes on the box-drawing chars in tool output)
        cmd.env("PYTHONUTF8", "1");
        if std::env::var("CHATUI_DEBUG").is_ok() {
            cmd.stderr(Stdio::inherit());
        } else {
            cmd.stderr(Stdio::null());
        }
        let mut child = cmd.stdout(Stdio::piped()).stdin(Stdio::piped()).spawn()?;
        let stdin = child.stdin.take().expect("piped stdin");
        let stdout = child.stdout.take().expect("piped stdout");
        let (tx, rx) = mpsc::channel();
        std::thread::spawn(move || {
            for line in BufReader::new(stdout).lines() {
                let Ok(l) = line else { break };
                let l = l.trim();
                if l.is_empty() {
                    continue;
                }
                if let Ok(ev) = serde_json::from_str::<Event>(l) {
                    let stop = matches!(ev, Event::Done);
                    if tx.send(ev).is_err() {
                        break;
                    }
                    if stop {
                        break;
                    }
                }
            }
            let _ = tx.send(Event::Done);
        });
        Ok(Backend { stdin, child, rx })
    }

    /// Fire one command at the backend; errors mean the child is gone.
    pub fn send(&mut self, value: serde_json::Value) {
        let _ = writeln!(self.stdin, "{value}");
        let _ = self.stdin.flush();
    }

    /// True once the child process has exited (terminal restore safety).
    pub fn exited(&mut self) -> bool {
        matches!(self.child.try_wait(), Ok(Some(_)))
    }
}
#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn resolved_event_deserializes() {
        let e: Event = serde_json::from_str(r#"{"type":"resolved","id":3}"#).unwrap();
        assert!(matches!(e, Event::Resolved { id: 3 }));
    }
}
