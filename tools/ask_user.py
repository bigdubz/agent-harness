"""ask_user tool: pause the agent loop and ask the user a question.

Returns the user's answer verbatim as a plain string, or an
[ERROR]/[NO ANSWER] marker for the agent to handle.
"""

from . import send_to


def ask_user(question) -> str:
    """Ask the user a question on stdin and return their answer."""
    if not question or not str(question).strip():
        return "[ERROR] No question provided."

    send_to.ping(f"[question] {str(question).strip()}")
    print(f"  [question] {str(question).strip()}")
    try:
        answer = input("  Your answer: ").strip()
    except (EOFError, KeyboardInterrupt):
        print()  # keep the shell tidy after ctrl-c
        return "[ERROR] No user available (stdin closed or interrupted)."

    if not answer:
        return "[NO ANSWER] The user skipped the question (empty input)."
    return answer