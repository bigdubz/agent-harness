#[path = "../src/wrap.rs"]
mod wrap;
#[path = "../src/markdown.rs"]
mod markdown;

/// Visual check: prints the rendered table so the shape can be eyeballed
/// (cargo test --test table_check -- --nocapture).
#[test]
fn print_table() {
    let width: usize = std::env::var("TABLE_WIDTH")
        .ok()
        .and_then(|v| v.parse().ok())
        .unwrap_or(120);
    let text = std::fs::read_to_string(
        std::env::var("TABLE_MD").unwrap_or_else(|_| "tests/table.md".to_string()),
    )
    .expect("tests/table.md");
    for l in markdown::render(&text, width) {
        let s: String = l.spans.iter().map(|sp| sp.content.as_ref()).collect();
        println!("[{s}]");
    }
}
