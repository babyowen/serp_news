"""Isolate the daily batch's fallback extractors, including native browser calls."""
import contextlib
import json
import os
from pathlib import Path
import signal
import subprocess
import sys

# One pass now, then at most two attempts sharing the later budget. Startup,
# DNS, rendering, backoff and cleanup all run inside the same wall clock.
FIRST_SECONDS = 35
RETRY_SECONDS = 55


def _stop_tree(child):
    if os.name == "posix":
        with contextlib.suppress(ProcessLookupError):
            os.killpg(child.pid, signal.SIGKILL)
    else:
        with contextlib.suppress(OSError, subprocess.TimeoutExpired):
            subprocess.run(["taskkill", "/PID", str(child.pid), "/T", "/F"],
                           timeout=3, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        child.kill()


def _run(command, payload, seconds):
    # A thread timeout would leave the blocked browser alive. Keep each page
    # in its own session, with stdin for URLs and stdout reserved for results.
    with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          start_new_session=True, text=True, encoding="utf-8") as child:
        try:
            output, _ = child.communicate(json.dumps(payload), timeout=seconds)
        except BaseException:
            _stop_tree(child)
            raise
        if child.returncode:
            raise ChildProcessError(f"body worker exited with status {child.returncode}")
        return json.loads(output)


def fetch_batch_body(url, *, retry=False):
    seconds = RETRY_SECONDS if retry else FIRST_SECONDS
    try:
        text, count, custom = _run(
            [sys.executable, "-B", str(Path(__file__).resolve())],
            {"url": url, "attempts": 2 if retry else 1}, seconds)
    except subprocess.TimeoutExpired:
        raise TimeoutError(f"正文抓取超过 {seconds} 秒") from None
    return text, count, custom


if __name__ == "__main__":
    request = json.load(sys.stdin)
    # Legacy modules print startup diagnostics. Keep them out of the JSON pipe.
    with open(os.devnull, "w") as sink, contextlib.redirect_stdout(sink):
        from fetch_content import fetch_article_content
        result = fetch_article_content(request["url"], max_retries=request["attempts"])
    json.dump(result, sys.stdout)
