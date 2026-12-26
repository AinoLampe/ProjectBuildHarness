"""Whether a real `claude -p` call could succeed here."""

import json
import os
import shutil

from harness.processes import run_process


def claude_can_call_a_model() -> bool:
    if shutil.which("claude") is None:
        return False
    if os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("CLAUDE_CODE_OAUTH_TOKEN"):
        return True
    try:
        status = json.loads(run_process(["claude", "auth", "status"], timeout=60).stdout)
        return bool(status["loggedIn"])
    except Exception:  # not installed properly, too old, no answer
        return False
