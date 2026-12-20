import os
import subprocess

def run_command(command: str, working_dir: str = None, timeout_seconds: int = 30) -> str:
    """Run a shell command on the local machine and return its output."""
    if working_dir is not None:
        if not os.path.isdir(working_dir):
            return f"[ERROR] working_dir not found or not a directory: {working_dir}"

    try:
        result = subprocess.run(
            command,
            shell=True,
            cwd=working_dir,
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
        )
    except subprocess.TimeoutExpired as e:
        partial = e.stdout or ""
        if isinstance(partial, bytes):
            partial = partial.decode("utf-8", errors="replace")
        partial = partial.strip()
        tag = f"[TIMEOUT after {timeout_seconds}s, command killed]"
        return f"{tag}\n{partial}" if partial else tag
    except OSError as e:
        return f"[ERROR] could not start command: {e}"

    output = result.stdout.strip()
    if result.stderr:
        output += ("\n" if output else "") + f"[STDERR]\n{result.stderr.strip()}"
    if result.returncode != 0:
        output = f"[EXIT CODE {result.returncode}]\n{output}"
    return output or "[no output]"
