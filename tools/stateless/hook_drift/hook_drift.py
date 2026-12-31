#!/usr/bin/env python3
"""Whether each deployed hook still matches the copy this repo ships.

Hooks are per-mind files outside git — `staged-hooks/INSTALL.md` says it
plainly: editing one is deploying it. What nothing did until now was look
back afterwards, so a mind could run a hook years older than the staged
original and the only symptom was the behaviour that hook was supposed to
provide, quietly absent.

On 2026-11-13 that cost real money. Hex's `rotation_check.py` predated the
rename of `OWNER_TYPE` to `SURFACE`, so its live-session pre-flight queried
the gateway with an empty client type. Scoped by `client_type=broker` that
query answered with Hex's row and one active session; unscoped it answered
3060 rows with none of them active. The hook read that as "no active
session", returned before composing, and did so on every pass for weeks —
the transcript reached ~950k tokens and was resent uncached every turn,
emptying the Claude allowance in about ninety minutes a cycle.

A deployed copy is allowed to differ from the staged one in exactly two
things, and the manifest names both per target: the mind's own project-root
variable prefix and that variable's default path. Both are substituted for
placeholders before hashing. That is the whole reason this is a comparison
and not `sha256sum` — every mind's copy carries its own root, so a plain
checksum would report every target forever and be ignored by the second day.

What it does not catch: an in-place edit that happens to normalize to the
staged bytes. Nothing short of signing would, and a report that claims more
than it checks is worse than one that states its limit.

Rows for minds in SET_ASIDE_MINDS are listed and not counted, and never read over the network. Exit code is the gate: 0 when every counted target matches, 1 when any has drifted
or is missing, so a scheduled run can decide whether to spend a session on
it without a model reading anything.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path

#: Stand-ins for the two things a deployed copy may legitimately differ in.
#: Deliberately not valid Python or a plausible path, so a substitution can
#: never collide with something the file already said.
_MIND_PLACEHOLDER = "<<MIND>>"
_ROOT_PLACEHOLDER = "<<ROOT>>"

#: How long to wait on a remote read. A host that is merely asleep should be
#: reported as unreachable rather than hanging a scheduled run.
_SSH_TIMEOUT_SECONDS = 20


#: How every copy declares the two things it is allowed to differ in. Each
#: hook reads its project root from ``<MIND>_PROJECT_ROOT`` with that mind's
#: own path as the default, so the file states its own identity and the
#: comparison does not have to be told it.
_IDENTITY = re.compile(
    r'["\']([A-Z][A-Z0-9]*)_PROJECT_ROOT["\']\s*,\s*["\']([^"\']*)["\']'
)


def _identity(text: str) -> tuple[str, str]:
    """The mind prefix and project root this copy declares, or empty strings.

    Read from the file rather than the manifest on purpose: each side of the
    comparison has to be normalized against *its own* identity. Normalizing
    both against the target's leaves the staged copy still carrying the name
    of the mind it was authored on, so only that mind ever matches — which is
    the first way this was written and the reason it reported drift against a
    file differing in nothing else.
    """
    found = _IDENTITY.search(text)
    if not found:
        return "", ""
    return found.group(1), found.group(2)


#: The shapes a mind's name takes in these files, as a format string each.
#: Substituting the bare name instead is what the first version did, and a
#: mind called Hex broke it immediately: ``uuid4().hex`` in a comment became
#: ``uuid4().<<MIND>>`` on that mind's copy and nowhere else, so its hook was
#: reported as drifted over a word Python owns. Word boundaries do not help —
#: in ``.hex`` the name *is* a whole word. Only the identifiers the identity
#: actually builds are substituted, and nothing else is touched.
_MIND_FORMS = (
    "{upper}_PROJECT_ROOT",
    "{upper}_ROOT",
    "{lower}_root",
    "{lower}'s",
)


#: Where a hook running in a container looks for its project, whatever the mind: the
#: image's fixed path. A copy's own root default can be this very path (Hex's folder is
#: /usr/src/app), and then the root and the container default are one string in its
#: file but two different things in the staged copy, so a comparison that replaced only
#: the root called Hex's correct copy out of date. The two are made one only when the
#: deployed copy's own root IS this path; a copy whose root is another folder and whose
#: container default was swapped for it still reads as out of date.
_CONTAINER_DEFAULT = "/usr/src/app"


def _normalize(text: str, collapse_container_default: bool = False) -> str:
    """The file with its own per-mind identity replaced by placeholders.

    The root goes first, defensively rather than because today's layouts need
    it: the substituted forms are specific enough (``<MIND>_ROOT``,
    ``<mind>_root``, ``<mind>'s``) that none of them appears inside any
    current root path, and a mutation pass confirmed swapping the order
    changes no result. A root of ``/opt/<mind>_root`` would change that, and
    the order costs nothing.
    """
    mind, root = _identity(text)
    out = text
    if root:
        out = out.replace(root, _ROOT_PLACEHOLDER)
    if collapse_container_default:
        out = out.replace(_CONTAINER_DEFAULT, _ROOT_PLACEHOLDER)
    if mind:
        for form in _MIND_FORMS:
            written = form.format(upper=mind, lower=mind.lower())
            placeheld = form.format(upper=_MIND_PLACEHOLDER,
                                    lower=_MIND_PLACEHOLDER)
            out = out.replace(written, placeheld)
    return out


def render(text: str, mind: str, root: str) -> str:
    """The staged copy as one particular mind runs it: the staged identity
    replaced by that mind's own name prefix and root default.

    The exact reverse of what ``_normalize`` takes out, so a copy rendered here
    always compares equal to its staged original and the installer cannot
    produce a copy the check would then call drifted. A staged copy declaring
    no identity is returned as it is.
    """
    staged_mind, staged_root = _identity(text)
    if not staged_mind:
        return text
    out = _normalize(text)
    for form in _MIND_FORMS:
        placeheld = form.format(upper=_MIND_PLACEHOLDER, lower=_MIND_PLACEHOLDER)
        out = out.replace(placeheld, form.format(upper=mind.upper(), lower=mind.lower()))
    return out.replace(_ROOT_PLACEHOLDER, root)


def identity_of(text: str) -> tuple[str, str]:
    """The mind prefix and root default a deployed copy declares (see ``_identity``)."""
    return _identity(text)


def _collapse_for(deployed_text: str) -> bool:
    """Whether the container default is one thing with the root: only when the
    deployed copy's own root is the container default."""
    return _identity(deployed_text)[1] == _CONTAINER_DEFAULT


def matches(staged_text: str, deployed_text: str) -> bool:
    """Whether a deployed copy is the staged one, as ``compare`` judges it."""
    collapse = _collapse_for(deployed_text)
    return _digest(staged_text, collapse) == _digest(deployed_text, collapse)


def _digest(text: str, collapse_container_default: bool = False) -> str:
    return hashlib.sha256(_normalize(text, collapse_container_default).encode("utf-8", "replace")).hexdigest()


def _read_local(path: str) -> str | None:
    try:
        return Path(path).read_text(errors="replace")
    except OSError:
        return None


def _read_remote(host: str, path: str) -> str | None:
    """``cat`` over ssh, as bytes.

    Bytes rather than ``text=True`` because that decodes strictly and raises
    ``UnicodeDecodeError`` outside the clause below — these files are full of
    em dashes, so one editor saving latin-1 on a remote host would end the
    whole run with a traceback and no report, while the same bytes read
    locally are repaired silently. ``-n`` because stdin is inherited
    otherwise, and an ssh run from a wrapper that pipes stdin eats it.
    """
    try:
        done = subprocess.run(
            ["ssh", "-n", "-o", "BatchMode=yes",
             "-o", f"ConnectTimeout={_SSH_TIMEOUT_SECONDS}", host, "cat", path],
            capture_output=True, timeout=_SSH_TIMEOUT_SECONDS * 2,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if done.returncode != 0:
        return None
    return done.stdout.decode("utf-8", "replace")


def _read_target(host: str, path: str) -> str | None:
    """The deployed file's text, or None when it could not be read.

    A missing file and an unreachable host are both None here and separated
    by the caller only in wording: either way there is nothing to compare,
    and that is the thing worth reporting.
    """
    if host in ("local", "", None):
        return _read_local(path)
    return _read_remote(host, path)


def resolve_target(target: dict) -> dict:
    """A manifest entry written for this machine. The manifest names no one's
    home and no address: ``$VAR`` expands in the host and the path, and ``~``
    expands here in a local target's path. A remote target's path keeps its
    ``~``, which the remote shell expands for its own user."""
    out = dict(target)
    host = os.path.expandvars(str(out.get("host", "local")))
    out["host"] = host
    if "path" in out:
        path = os.path.expandvars(str(out["path"]))
        out["path"] = os.path.expanduser(path) if host in ("local", "") else path
    return out


def resolve_dir(value: str | None) -> str | None:
    """A folder named in the manifest or on the command line, ``~`` and ``$VAR`` expanded."""
    return os.path.expanduser(os.path.expandvars(value)) if value else value


#: What a staged program may be: a hook program, by its ending.
HOOK_ENDINGS = (".py", ".sh")


def target_problem(hive_dir: Path | None, target: dict) -> str:
    """Why a manifest entry may not be read or installed, in plain words; "" when it
    may. The list is reviewed, but a slip in it must not turn a check or an install
    into the reading or writing of a file that is not a hook program: the staged
    file and the file it replaces must each be a program (``.py`` or ``.sh``), and a hive folder that is the top of the machine or has no hive in it is
    not accepted as the place the hive's programs are read from."""
    staged, path = str(target.get("staged", "")), str(target.get("path", ""))
    if not staged.endswith(HOOK_ENDINGS) or not path.endswith(HOOK_ENDINGS):
        return "a program that is not a .py or .sh file"
    if target.get("source") == "hive":
        if hive_dir is None:
            return "no hive folder is named"
        base = Path(hive_dir).resolve()
        if base == Path(base.anchor) or not (base / "minds" / "harness").is_dir():
            return "the hive folder named is not a hive checkout"
    return ""


def staged_file(staged_dir: Path, hive_dir: Path | None, target: dict) -> Path | None:
    """Where a target's staged program is, or None when the manifest names a place
    outside the folder it may read from.

    A target is staged under ``staged_dir`` by its relative path, or, with
    ``"source": "hive"``, under the hive checkout's own folder (``hive_dir``), which
    holds the one tracked copy of the programs this repository does not keep. Either
    way the path must be relative and stay inside its folder, so a manifest line
    cannot aim a read, and through the installer a write, at any other file.
    """
    rel = str(target.get("staged", ""))
    base = hive_dir if target.get("source") == "hive" else staged_dir
    if base is None or not rel or Path(rel).is_absolute():
        return None
    found = (Path(base) / rel).resolve()
    try:
        found.relative_to(Path(base).resolve())
    except ValueError:
        return None
    return found


#: Minds Daniel set aside on 5 December 2026 (8:23 PM and 9:11 PM Central):
#: Hex, Arnold, Zach and Dragoman must not hold anything up. Their rows are
#: listed, never read over the network (no connection is made to their machine; the status is set-aside), and never count toward the verdict or the exit code.
#: To take a mind back, remove its name here (empty the set to take all back).
#: Names are compared case-insensitively against each row's "mind" label.
SET_ASIDE_MINDS = frozenset({"hex", "arnold", "zach", "dragoman"})


def is_set_aside(row: dict) -> bool:
    return str(row.get("mind", "")).strip().lower() in SET_ASIDE_MINDS


def set_aside_note(rows: list[dict]) -> str:
    """One plain line per set-aside mind that has rows; empty when none."""
    lines = []
    for mind in sorted(SET_ASIDE_MINDS):
        n = sum(1 for r in rows if str(r.get("mind", "")).strip().lower() == mind)
        if n:
            lines.append(f"set aside on Daniel's word, not counted: {n} rows for "
                         f"{mind}; a clean verdict does not cover {mind}")
    return "\n".join(lines)


def compare(manifest_path: Path | str, staged_dir: Path | str,
            hive_dir: Path | str | None = None) -> list[dict]:
    """One row per target: whether its deployed hook matches the staged one.

    Reports every target, including the ones that could not be read. A report
    that omitted those would say the fleet is clean in precisely the case
    where a mind has no hook installed at all.
    """
    manifest = json.loads(Path(manifest_path).read_text())
    staged_root = Path(staged_dir)
    if not manifest.get("targets"):
        # Vacuously clean is the one answer this must never give. A key typo,
        # a truncated write, or an edit that drops the array would otherwise
        # produce "clean: true" and exit 0 — the same stale-record failure
        # with no symptom that this tool exists to catch, one level up.
        return [{"status": "no-targets", "staged": "", "host": "",
                 "path": str(manifest_path), "mind": ""}]
    rows: list[dict] = []
    for target in manifest.get("targets", []):
        target = resolve_target(target)
        staged_rel = target.get("staged", "")
        mind = target.get("mind", "")
        host = target.get("host", "local")
        path = target.get("path", "")
        row: dict = {
            "staged": staged_rel, "host": host, "path": path, "mind": mind,
        }
        if str(mind).strip().lower() in SET_ASIDE_MINDS and host != "local":
            # Set aside on Daniel's word: listed, never read over the network. A machine that is
            # down would otherwise hold this check up for each row's connection time.
            row["status"] = "set-aside"
            rows.append(row)
            continue
        refused = target_problem(Path(hive_dir) if hive_dir else None, target)
        if refused:
            row["status"] = "target-refused"
            row["why"] = refused
            rows.append(row)
            continue
        staged_at = staged_file(staged_root, Path(hive_dir) if hive_dir else None, target)
        staged_text = _read_local(str(staged_at)) if staged_at else None
        if staged_text is None:
            row["status"] = "staged-copy-unreadable"
            rows.append(row)
            continue
        deployed_text = _read_target(host, path)
        if deployed_text is None:
            row["status"] = "missing"
            rows.append(row)
            continue
        collapse = _collapse_for(deployed_text)
        staged_digest = _digest(staged_text, collapse)
        deployed_digest = _digest(deployed_text, collapse)
        # Whether normalization did anything. A copy declaring no
        # ``<MIND>_PROJECT_ROOT`` — the codex hooks read ``HIVE_PROJECT_DIR``
        # instead — is compared byte for byte, which is right for a single
        # target and reports permanent drift the moment that file is deployed
        # to a second mind. Saying so beats a report that reads identically
        # either way.
        row["normalized"] = bool(_identity(staged_text)[0]
                                 and _identity(deployed_text)[0])
        row["status"] = "matches" if staged_digest == deployed_digest else "drifted"
        row["staged_digest"] = staged_digest
        row["deployed_digest"] = deployed_digest
        rows.append(row)
    return rows


def main(argv: list[str] | None = None) -> int:
    repo_root = Path(__file__).resolve().parents[3]
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--manifest", default=str(repo_root / "staged-hooks" / "targets.json"),
        help="where each staged hook is installed",
    )
    parser.add_argument(
        "--staged-dir", default=str(repo_root / "staged-hooks"),
        help="the staged copies the targets are compared against",
    )
    parser.add_argument(
        "--hive-dir", default=None,
        help="the hive-mind checkout holding the tracked programs a target with "
             "\"source\": \"hive\" is compared against (default: the manifest's "
             "\"hive_dir\")",
    )
    args = parser.parse_args(argv)

    try:
        args.hive_dir = resolve_dir(args.hive_dir or json.loads(
            Path(args.manifest).read_text()).get("hive_dir"))
        rows = compare(args.manifest, args.staged_dir, args.hive_dir)
    except (OSError, ValueError) as exc:
        # Exit 2, not 1: a gate that cannot read its own manifest has not
        # found drift, and reporting a typo with the same status as real drift
        # sends a session to fix the wrong thing.
        print(json.dumps({"clean": False, "error": f"{type(exc).__name__}: {exc}",
                          "manifest": args.manifest, "targets": []}, indent=2))
        return 2

    for r in rows:
        if is_set_aside(r):
            r["set_aside"] = True
    counted = [r for r in rows if not is_set_aside(r)]
    note = set_aside_note(rows)
    clean = bool(counted) and all(r["status"] == "matches" for r in counted)
    rows_all, rows = rows, counted
    print(json.dumps({
        "clean": clean,
        "set_aside_note": note,
        "drifted": [r["path"] for r in rows if r["status"] == "drifted"],
        "missing": [r["path"] for r in rows if r["status"] == "missing"],
        "unusable": [r["path"] for r in rows
                     if r["status"] in ("staged-copy-unreadable", "no-targets",
                                         "target-refused")],
        "compared_bytewise": [r["path"] for r in rows
                              if r.get("normalized") is False],
        "targets": rows_all,
    }, indent=2))
    if note:
        print(note, file=sys.stderr)
    return 0 if clean else 1


if __name__ == "__main__":
    sys.exit(main())
