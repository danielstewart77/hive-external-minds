#!/usr/bin/env python3
"""Install the staged hooks over the copies each mind runs, the way the drift
check reads them.

``cp`` cannot do this for a hook that carries its mind's own name and project
root: one staged program serves every mind, and each mind's copy is the staged
one with that mind's own name prefix and root written in. This writes that
copy, so what it installs is exactly what ``hook_drift`` then calls matching.

For each target in the manifest (all of them, or the ones named with ``--mind``
and ``--path``):

* the copy a mind runs is the staged program with the identity that mind's
  existing copy declares, so its own folder survives the install. A target with
  no copy yet takes ``root`` from the manifest entry, and without one is refused
  by name rather than given a guess;
* the file it replaces is kept beside it under a dated name,
  ``<name>.before-install-<UTC date and time>`` (``.1``, ``.2`` if two land in the
  same second), so nothing is lost;
* what the copy being replaced has that the staged one lacks is printed, whole and
  with anything that looks like a key blanked, BEFORE anything is written;
* a rotation check also gets the notes module (``shared/save_notes.py``) in the
  same folder, which it needs to leave the notes a failed save asks for.

A dry run unless ``--install`` is given. Nothing is started, stopped or
restarted. A target on another host is named and left to be installed there:
this never writes through ssh.

Exit 0 when every selected target is (or was made) the staged copy, 1 when any
could not be installed, 2 when the manifest cannot be read.
"""

from __future__ import annotations

import argparse
import datetime
import difflib
import json
import os
import re
import sys
import tempfile
from pathlib import Path

from tools.stateless.hook_drift import hook_drift

#: The module every rotation check imports from its own folder.
NOTES_MODULE = "shared/save_notes.py"


def _keep(path: Path) -> Path:
    """Copy ``path`` beside itself under a dated name; the copy's path."""
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    backup = path.with_name(f"{path.name}.before-install-{stamp}")
    n = 0
    while backup.exists():  # an earlier backup is never overwritten
        n += 1
        backup = path.with_name(f"{path.name}.before-install-{stamp}.{n}")
    backup.write_bytes(path.read_bytes())
    return backup


def _write(path: Path, data: bytes, mode: int = 0o755) -> None:
    """Replace ``path`` whole or not at all: a hook run during the install sees the
    old file or the new one, never half of either. A name that is a link is written
    through to the file it points at, so the link stays a link. The temporary name is
    made fresh in the same folder, so two installs at once cannot meet on one name."""
    path = Path(os.path.realpath(path))
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".install-tmp",
                                    dir=path.parent)
    try:
        with os.fdopen(handle, "wb") as out:
            out.write(data)
        os.chmod(name, mode)
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


#: What is blanked in a line shown before an install, and the rule where in doubt: blank.
#: A line is shown so the operator can judge what an install would take away, so what
#: names how a program works stays readable and nothing that could be a key is shown.
#:
#: Hidden: (1) whatever follows a name that says it is a secret (key, token, secret,
#: password, passwd, pwd, pass, bearer, authorization, auth, credential, cookie, found
#: anywhere inside a longer name too) and a ``:`` or ``=``; for bearer, authorization,
#: secret, password and pwd a space is enough; the one value left showing is a plain
#: reference to a variable ($NAME, ${NAME} or ${NAME:-}). (2) Any other piece of 8 or
#: more characters (a line is cut at spaces, quotes and at ``=`` and ``:``) that is 20
#: or more long, or mixes letters with digits.
#: Shown although it matches (2), because a key does not look like it: a reference to a
#: variable; the name of a program or variable (lower-case words joined by ``_`` or ``.``,
#: or upper-case words joined by ``_``, each part 12 or fewer letters); and a path that
#: starts with ``/``, ``./``, ``../`` or ``~/`` and is all lower-case with at most three
#: digits to a part.
#: (3) Hidden to the end of the line: see ``_LINE_TAIL``, ``_USER_OPTION`` and ``_USERINFO``.
#: What this cannot catch, and so can show: a key of 8 to 19 letters of one case written
#: beside a name that does not say it is a secret; a key of up to four lower-case words
#: joined by ``_`` or ``.`` none of which says it is a secret; a key written after the
#: word key or token with only a space; a key written like a path with two or more ``/``
#: and parts of 16 or fewer letters, or one ``/`` and no file ending; and a short password written after a ``-p`` option.
_NAMED = re.compile(r"(?i)((?:key|token|secret|passw(?:or)?d|pwd|pass|bearer|authorization|auth|cred\w*|cookie)"
                    r"[\w.-]*)(\s*[:=]\s*|\s+)([\"']?(?:bearer\s+)?)([^\s\"',;)]+)")
_SPACE_ONLY_FOR = re.compile(r"(?i)(?:secret|passw(?:or)?d|pwd|bearer|authorization)")
_REFERENCE = re.compile(r"\$\{?[A-Za-z_][A-Za-z0-9_]*(?::-)?\}?")
_PIECE = re.compile(r"[A-Za-z0-9._~+/$\{\}-]{8,}")
_NAME_LOWER = re.compile(r"[a-z]{1,12}(?:[_.][a-z]{1,12})+")
_NAME_UPPER = re.compile(r"[A-Z]{1,12}(?:_[A-Z]{1,12})+")
_PATH = re.compile(r"(?:/|\./|\.\./|~/)[a-z0-9._/-]*")
_PATH_EXT = re.compile(r"\.(?:py|sh|md|json|jsonl|toml|env|log|txt|yaml|yml|conf|key)")
_SECRET_WORD = re.compile(r"(?i)(?:key|token|secret|pass|pwd|cred|auth|cookie|bearer)")
#: Hidden to the end of the line, whatever it looks like: the value of a name that says
#: it is a secret by ``:`` or ``=`` when the name is authorization, secret, password,
#: passwd or pwd (a value of several words, or ``Basic <base64>``); the argument of a
#: ``-u`` or ``--user`` option (``user:password``); and the user and password of an
#: address (``scheme://user:password@host``).
_LINE_TAIL = re.compile(r"(?i)\b((?:authorization|secret|passw(?:or)?d|pwd)[\w.-]*\s*[:=]\s*).+$")
_USER_OPTION = re.compile(r"(\s(?:-u|--user)(?:\s+|=))\S+")
_USERINFO = re.compile(r"(://)[^\s/@]+@")


def _plain(piece: str) -> bool:
    """A piece that names a program, a variable or a place and cannot be a key."""
    rest = _REFERENCE.sub("", piece).strip("{}-")
    if not rest:
        return True
    if _NAME_LOWER.fullmatch(rest):
        parts = re.split(r"[_.]", rest)
        return len(parts) <= 4 and not any(_SECRET_WORD.search(x) for x in parts[:-1] + parts[-1:]
                                            if x not in ("py", "sh"))
    if _NAME_UPPER.fullmatch(rest):
        return True
    if _PATH.fullmatch(rest) and all(sum(c.isdigit() for c in part) <= 3 for part in rest.split("/")):
        return bool(_PATH_EXT.search(rest)) or (rest.count("/") >= 2 and all(
            len(part) <= 16 for part in rest.split("/")))
    return False


def _blank_keys(line: str) -> str:
    line = _LINE_TAIL.sub(lambda m: m.group(1) + "<hidden>", line)
    line = _USER_OPTION.sub(lambda m: m.group(1) + "<hidden>", line)
    line = _USERINFO.sub(lambda m: m.group(1) + "<hidden>@", line)
    def named(m: re.Match) -> str:
        name, sep, quote, value = m.groups()
        if not sep.strip() and not _SPACE_ONLY_FOR.match(name):
            return m.group(0)   # "the key file", "a token of": prose, not a value
        if re.fullmatch(r"\$(?:[A-Za-z_][A-Za-z0-9_]*|\{[A-Za-z_][A-Za-z0-9_]*(?::-)?\})\"?", value):
            return m.group(0)
        if not re.search(r"[A-Za-z0-9]", value):
            return m.group(0)
        return name + sep + quote + "<hidden>"
    line = _NAMED.sub(named, line)

    def piece(m: re.Match) -> str:
        w = m.group(0)
        if _plain(w):
            return w
        if len(w) >= 20 or (re.search(r"[A-Za-z]", w) and re.search(r"\d", w)):
            return "<hidden>"
        return w
    return _PIECE.sub(piece, line)


def _live_only(deployed_text: str | None, wanted: str) -> list[str]:
    """Every line the copy a mind runs has that the copy about to replace it lacks:
    what an install would take away. Whole (no limit on count or length), with
    anything that looks like a key blanked (see ``_blank_keys``)."""
    if not deployed_text:
        return []
    return [_blank_keys(line[2:].rstrip())
            for line in difflib.ndiff(deployed_text.splitlines(), wanted.splitlines())
            if line.startswith("- ") and line[2:].strip()]


def _install_one(staged_root: Path, target: dict, *, install: bool,
                 hive_dir: str | None = None, say: bool = True) -> dict:
    staged_rel, path = target.get("staged", ""), target.get("path", "")
    row = {"mind": target.get("mind", ""), "path": path, "staged": staged_rel}
    if target.get("host", "local") not in ("local", "", None):
        row["status"] = "other-host"
        return row
    refused = hook_drift.target_problem(Path(hive_dir) if hive_dir else None, target)
    if refused:
        row.update(status="failed", why=f"the list names {refused}, so nothing was read or written")
        return row
    # A link in a mind's folder is never followed: not read for the lines an install
    # would take away, not copied into a dated copy, not written through. The mind
    # can read its own folder, and a link can point anywhere the operator can write.
    for named in (Path(path), Path(path).parent / "save_notes.py"):
        if named.is_symlink():
            row.update(status="failed", why=f"{named.name} there is a link, so nothing was "
                                            "read or written; remove the link and run it again")
            return row
    try:
        staged_at = hook_drift.staged_file(
            staged_root, Path(hive_dir) if hive_dir else None, target)
        if staged_at is None:
            row.update(status="failed", why="the staged path is not inside the folder it may "
                                            "be read from, so nothing was read or written")
            return row
        staged_text = staged_at.read_text()
    except OSError as exc:
        row.update(status="failed", why=f"the staged copy cannot be read ({type(exc).__name__})")
        return row
    deployed = Path(path)
    try:
        deployed_text = deployed.read_text(errors="replace") if deployed.is_file() else None
    except OSError as exc:
        row.update(status="failed", why=f"the copy there cannot be read ({type(exc).__name__}), "
                                        "so nothing was written for it")
        return row
    mind, root = hook_drift.identity_of(deployed_text) if deployed_text else ("", "")
    if not mind:
        # Nothing of the mind's own to keep: its name comes from the manifest and
        # its root from the manifest too, and a root nobody wrote is not guessed.
        mind = target.get("mind", "")
        root = target.get("root", "")
        if hook_drift.identity_of(staged_text)[0] and not root:
            row.update(status="failed", why="no copy there yet and the manifest names no "
                                            "root for this mind, so none was written")
            return row
    wanted = hook_drift.render(staged_text, mind, root) if root else staged_text
    problems = []
    notes = deployed.parent / "save_notes.py"
    notes_source = staged_root / NOTES_MODULE
    notes_wanted = notes_source.read_bytes() if notes_source.is_file() else None
    changed = wanted.encode() != (deployed.read_bytes() if deployed.is_file() else None)
    notes_changed = (notes_wanted is not None and "rotation_check" in staged_rel
                     and target.get("source") != "hive"  # the hive's own list has its own entry
                     and (not notes.is_file() or notes.read_bytes() != notes_wanted))
    if not changed and not notes_changed:
        row["status"] = "already"
        return row
    row["status"] = "would-install" if not install else "installed"
    row["replaced_copy_has_lines_the_staged_one_lacks"] = _live_only(deployed_text, wanted)
    # Said now, before the first byte is written, not left to the summary at the end.
    lost = row["replaced_copy_has_lines_the_staged_one_lacks"]
    if say:
        print(f"{path}: the copy there has {len(lost)} line(s) the staged one lacks"
              + (":" if lost else "."), file=sys.stderr)
        for line in lost:
            print(f"    - {line}", file=sys.stderr)
        sys.stderr.flush()
    row["replaces"] = []
    if install:
        try:
            if changed:
                if deployed.is_file():
                    row["replaces"].append(str(_keep(deployed)))
                _write(deployed, wanted.encode())
            if notes_changed:
                if notes.is_file():
                    row["replaces"].append(str(_keep(notes)))
                _write(notes, notes_wanted, 0o644)
        except OSError as exc:
            row.update(status="failed", why=f"{type(exc).__name__}: {exc.strerror or exc}")
    row["files"] = [n for n, c in ((deployed.name, changed), (notes.name, notes_changed)) if c]
    return row


def main(argv: list[str] | None = None) -> int:
    repo_root = Path(__file__).resolve().parents[3]
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--manifest", default=str(repo_root / "staged-hooks" / "targets.json"))
    ap.add_argument("--staged-dir", default=str(repo_root / "staged-hooks"))
    ap.add_argument("--mind", action="append", default=[],
                    help="only this mind's targets (the manifest's label, any case); repeatable")
    ap.add_argument("--path", action="append", default=[],
                    help="only the target installed at exactly this path; repeatable")
    ap.add_argument("--hive-dir", default=None,
                    help="the hive-mind checkout the targets marked source hive are read from "
                         "(default: the manifest's hive_dir)")
    ap.add_argument("--install", action="store_true", help="really write; otherwise a dry run")
    args = ap.parse_args(argv)
    try:
        targets = [hook_drift.resolve_target(t) for t in
                   json.loads(Path(args.manifest).read_text()).get("targets") or []]
    except (OSError, ValueError) as exc:
        print(json.dumps({"error": f"{type(exc).__name__}: {exc}", "manifest": args.manifest}))
        return 2
    minds = {m.upper() for m in args.mind}
    chosen = [t for t in targets
              if (not minds or str(t.get("mind", "")).upper() in minds)
              and (not args.path or t.get("path") in args.path)]
    if not chosen:
        print(json.dumps({"error": "no target in the manifest matches what was asked for"}))
        return 1
    hive_dir = hook_drift.resolve_dir(
        args.hive_dir or json.loads(Path(args.manifest).read_text()).get("hive_dir"))
    # Every copy's lost lines are said first, for all targets, before any is written.
    rows = [_install_one(Path(args.staged_dir), t, install=False, hive_dir=hive_dir)
            for t in chosen]
    if args.install:
        rows = [_install_one(Path(args.staged_dir), t, install=True, hive_dir=hive_dir,
                             say=False) for t in chosen]
    print(json.dumps({"install": args.install, "targets": rows}, indent=2))
    return 1 if any(r["status"] == "failed" for r in rows) else 0


if __name__ == "__main__":
    sys.exit(main())
