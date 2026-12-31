"""The edge cron scripts take the key from the key file only when it is a key.

Requirement 21: `soul_review_cron.sh` and `context_budget_cron.sh` read
`MIND_KEY_FILE` at each run. A good key in the file is the bearer the dispatch
presents; a half-written or garbled file is not used and the environment's key
stands. The real scripts run; the stand-ins are `curl` (the gateway) and, for
the budget gate, the interpreter that measures the preamble.
"""
import os
import subprocess
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
FILE_KEY = "file-key-0123456789abcdef"  # secret-guard: allow - invented fixture
ENV_KEY = "env-key-0123456789abcdef"  # secret-guard: allow - invented fixture


def _run(script: str, tmp_path: Path, file_text: str | None) -> str:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "curl.log"
    (bin_dir / "curl").write_text(
        "#!/usr/bin/env bash\n"
        'printf "%s\\n" "$*" >> "$CURL_LOG"\n'
        'case "$*" in *"/message"*) printf \'{"ok":true}\';; '
        '*) printf \'{"id":"sess-1"}\';; esac\n')
    (bin_dir / "curl").chmod(0o755)
    # The budget gate's interpreter: reports over the ceiling.
    venv = tmp_path / ".venv" / "bin"
    venv.mkdir(parents=True)
    (venv / "python").write_text(
        "#!/usr/bin/env bash\n"
        'echo \'{"total_tokens_est": 9, "ceiling_tokens": 1}\'; exit 1\n')
    (venv / "python").chmod(0o755)
    env = dict(
        os.environ, PATH=f"{bin_dir}:{os.environ['PATH']}", CURL_LOG=str(log),
        HIVE_PROJECT_DIR=str(tmp_path), COMMS_URL="http://gateway:8426",
        MIND_ID="5f3c2a1e-8b7d-4c6e-9a0f-1d2e3f4a5b6c", MIND_KEY=ENV_KEY)
    env.pop("COMMS_BEARER_TOKEN", None)
    if file_text is not None:
        key_file = tmp_path / "key"
        key_file.write_text(file_text)
        env["MIND_KEY_FILE"] = str(key_file)
    done = subprocess.run(["bash", str(SCRIPTS / script)], capture_output=True,
                          text=True, env=env, timeout=60)
    assert done.returncode == 0, done.stdout + done.stderr
    return log.read_text()


@pytest.mark.parametrize("script", ["soul_review_cron.sh", "context_budget_cron.sh"])
def test_a_good_key_in_the_file_is_the_bearer_the_cron_presents(script, tmp_path):
    sent = _run(script, tmp_path, FILE_KEY + "\n")
    assert f"Bearer {FILE_KEY}" in sent
    assert ENV_KEY not in sent


@pytest.mark.parametrize("script", ["soul_review_cron.sh", "context_budget_cron.sh"])
@pytest.mark.parametrize("garbled", ["", "short", "half a key-0123456789"])
def test_a_garbled_key_file_is_not_used_and_the_environment_key_stands(script, garbled, tmp_path):
    sent = _run(script, tmp_path, garbled)
    assert f"Bearer {ENV_KEY}" in sent
