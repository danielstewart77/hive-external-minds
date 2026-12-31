#!/usr/bin/env python3
"""Measure the static content handed to every new session, against a ceiling.

Static means: loaded identically into every session regardless of what the
conversation is about — the project instruction files, the auto-memory index,
the soul, the standing rules, and the name-and-description lines the harness
builds its skill and agent listings from.

Deliberately *not* measured: the rotation digest, the decay-weighted recent
memory, the per-turn similarity recall, and the conversation itself. Those are
dynamic, sized by the work in hand, and a big one is a session doing its job
rather than a budget being blown. Folding them in makes the number move for
reasons no edit could fix, which is how a budget stops being actionable.

Exit code is the gate: 0 under the ceiling, 1 over it, so cron can decide
whether to spend a session on remediation without a model reading anything.
A source that cannot be read is reported as unknown and never as zero —
a missing file silently scoring nothing is how a budget passes while the
thing it measures is the item that broke.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path

# The divisor is named rather than hidden so the figure can be argued with.
# English prose with markdown punctuation runs a little under four bytes to
# the token; 3.8 is the measured ratio for these files against the harness's
# own reported usage, and it is only ever used for reporting.
BYTES_PER_TOKEN = 3.8
DEFAULT_CEILING_TOKENS = 8_000

PROJECT_DIR = Path(
    os.environ.get("HIVE_PROJECT_DIR", "~/Storage/hive-edge-mind-skippy")
).expanduser()
HOME = Path.home()
MEMORY_INDEX = (
    HOME / ".claude/projects/-home-daniel-Storage-hive-edge-mind-skippy/memory/MEMORY.md"
)
SKILL_GLOBS = (
    ".claude/skills/*/SKILL.md",
    ".claude/plugins/marketplaces/*/*/skills/*/SKILL.md",
    ".claude/plugins/*/skills/*/SKILL.md",
)
AGENT_GLOB = ".claude/agents/*.md"


def _file_bytes(path: Path) -> tuple[int | None, str]:
    try:
        return path.stat().st_size, "ok"
    except FileNotFoundError:
        return None, "absent"
    except OSError as exc:
        return None, f"unreadable: {exc.strerror}"


def _lucent(path: str, params: str = "") -> tuple[object | None, str]:
    base = os.environ.get("LUCENT_URL_SELF") or os.environ.get("LUCENT_URL", "")
    token = os.environ.get("MIND_KEY") or os.environ.get("LUCENT_BEARER_TOKEN") or os.environ.get(
        "COMMS_BEARER_TOKEN", ""
    )
    if not base:
        return None, "no lucent url in the environment"
    req = urllib.request.Request(
        f"{base.rstrip('/')}{path}{params}",
        headers={"Authorization": f"Bearer {token}"},
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return json.loads(resp.read().decode()), "ok"
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return None, f"lucent unreachable: {exc}"


def _standing_rules() -> tuple[int | None, str, int]:
    """Bytes of the <standing-rules> block the per-turn hook injects."""
    body, state = _lucent("/memory/list", "?tier=standing&limit=100")
    if body is None:
        return None, state, 0
    entries = body.get("entries") if isinstance(body, dict) else body
    if not isinstance(entries, list):
        return None, "unexpected shape from lucent", 0
    mind_id = os.environ.get("MIND_ID", "")
    kept = [
        e for e in entries
        if not mind_id or e.get("mind_id") in (mind_id, "shared", None, "")
    ]
    # The hook renders one bullet per row; the two-byte "- " and the newline
    # are part of what the model is handed.
    total = sum(len((e.get("content") or "").encode()) + 3 for e in kept)
    return total + len("<standing-rules>\n\n</standing-rules>"), "ok", len(kept)


def _soul() -> tuple[int | None, str, int]:
    base = os.environ.get("LUCENT_URL_SELF") or os.environ.get("LUCENT_URL", "")
    token = os.environ.get("MIND_KEY") or os.environ.get("LUCENT_BEARER_TOKEN") or os.environ.get(
        "COMMS_BEARER_TOKEN", ""
    )
    name = (os.environ.get("MIND_NAME") or "").capitalize()
    if not base or not name:
        return None, "no lucent url or mind name in the environment", 0
    req = urllib.request.Request(
        f"{base.rstrip('/')}/graph/query",
        data=json.dumps({"names": [name], "depth": 1}).encode(),
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            body = json.loads(resp.read().decode())
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return None, f"lucent unreachable: {exc}", 0
    results = body.get("results") or []
    matches = (results[0].get("matches") or []) if results else []
    values = ((matches[0].get("properties") or {}).get("soul_values") or []) if matches else []
    if not values:
        return None, "no soul values on the mind node", 0
    rendered = "\n".join(["<soul>", *values, "</soul>"])
    return len(rendered.encode()), "ok", len(values)


_DESC = re.compile(r"^(name|description):\s*(.*(?:\n[ \t]+.*)*)", re.M)


def _frontmatter_bytes(paths: list[Path]) -> tuple[int, int]:
    """Bytes of the name and description lines, which is all the listing holds."""
    total = 0
    counted = 0
    seen: set[str] = set()
    for path in paths:
        real = str(path.resolve())
        if real in seen:
            continue
        seen.add(real)
        try:
            head = path.read_text(encoding="utf-8", errors="replace")[:8000]
        except OSError:
            continue
        fields = {m.group(1): m.group(2) for m in _DESC.finditer(head)}
        if "name" not in fields or "description" not in fields:
            continue
        total += len(fields["name"].encode()) + len(fields["description"].encode()) + 6
        counted += 1
    return total, counted


def collect(ceiling_tokens: int) -> dict:
    sources: list[dict] = []

    def add(key: str, label: str, size: int | None, state: str, note: str = "") -> None:
        row = {"source": key, "label": label, "bytes": size, "state": state}
        if size is not None:
            row["tokens_est"] = round(size / BYTES_PER_TOKEN)
        if note:
            row["note"] = note
        sources.append(row)

    for key, label, path in (
        ("project_claude_md", "repo CLAUDE.md", PROJECT_DIR / "CLAUDE.md"),
        ("project_claude_local_md", "repo CLAUDE.local.md", PROJECT_DIR / "CLAUDE.local.md"),
        ("home_claude_md", "home CLAUDE.md", HOME / "CLAUDE.md"),
        ("memory_index", "auto-memory MEMORY.md", MEMORY_INDEX),
    ):
        size, state = _file_bytes(path)
        add(key, label, size, state, str(path))

    size, state, count = _soul()
    add("soul", "soul block", size, state, f"{count} lines")

    size, state, count = _standing_rules()
    add("standing_rules", "standing-rules block", size, state, f"{count} rows")

    skills = [p for pat in SKILL_GLOBS for p in HOME.glob(pat)]
    size, count = _frontmatter_bytes(skills)
    add("skill_listing", "skill name and description lines", size, "ok", f"{count} skills")

    size, count = _frontmatter_bytes(list(HOME.glob(AGENT_GLOB)))
    add("agent_listing", "agent name and description lines", size, "ok", f"{count} agents")

    known = [s for s in sources if s["bytes"] is not None]
    unknown = [s["source"] for s in sources if s["bytes"] is None]
    total_bytes = sum(s["bytes"] for s in known)
    total_tokens = round(total_bytes / BYTES_PER_TOKEN)
    sources.sort(key=lambda s: -(s["bytes"] or 0))
    return {
        "ceiling_tokens": ceiling_tokens,
        "total_bytes": total_bytes,
        "total_tokens_est": total_tokens,
        "over_by_tokens": max(0, total_tokens - ceiling_tokens),
        "over_budget": total_tokens > ceiling_tokens,
        "unmeasured": unknown,
        "bytes_per_token": BYTES_PER_TOKEN,
        "sources": sources,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument(
        "--ceiling", type=int, default=int(
            os.environ.get("CONTEXT_BUDGET_CEILING_TOKENS", DEFAULT_CEILING_TOKENS)
        ),
        help="token ceiling for all static content (default %(default)s)",
    )
    args = ap.parse_args()
    report = collect(args.ceiling)
    json.dump(report, sys.stdout, indent=2)
    sys.stdout.write("\n")
    # Something unmeasurable is not a pass. The remediation session is the
    # only thing that can say whether an absent file is fine or is the bug.
    return 1 if (report["over_budget"] or report["unmeasured"]) else 0


if __name__ == "__main__":
    sys.exit(main())
