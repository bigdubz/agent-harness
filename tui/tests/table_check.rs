#[path = "../src/wrap.rs"]
mod wrap;
#[path = "../src/markdown.rs"]
mod markdown;

#[test]
fn print_table() {
    let text = "| fix | where | result |\n|-----|-------|--------|\n| `\\n` handling | wrap.rs | code keeps its lines |\n| line-start spaces | wrap.rs | indentation survives |\n| unit tests | wrap.rs | 14/14 passing |";
    for (i, l) in text.split('\n').enumerate() {
        println!("line {i}: {l:?}");
    }
    let out = markdown::render(text, 60);
    println!("render produced {} lines", out.len());
    for l in out {
        let s: String = l.spans.iter().map(|sp| sp.content.as_ref()).collect();
        println!("[{s}]");
    }
}
