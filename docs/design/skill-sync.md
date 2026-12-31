# Skill sync, the file editor, and what the repo ships

## Skill sync

A mind can switch harness mid-conversation, so every skill and agent it
runs has to exist in every harness's form at once. Each has exactly one
**reference** copy, harness-neutral, on the mind's own disk —
`minds/<name>/reference/skills/<skill>/` and
`minds/<name>/reference/agents/<agent>.md` — and `skill_reference.py`
renders it into each harness: a Claude skill directory and agent markdown
under `$CLAUDE_CONFIG_DIR`, a Codex `SKILL.md` and `agents/<name>.toml`
under `$CODEX_HOME`, and a dsh skill directory and delegate tool under
`$DSH_HOME`. Only Claude's home has a default. Codex's and dsh's are found
by the rule the adapters run them by; a mind that declares neither gets
nothing rendered for that harness — never `~/.codex` or `~/.dsh`, which on
this workstation are another mind's live homes — and `setup.sh` declares
both inside the install when it scaffolds a mind: `CODEX_HOME` in `.env`,
and dsh's by creating `minds/<name>/.dsh`.
dsh's `subagent` tool cannot pick a named preset — a child always joins its parent's composition — so a dsh agent is one
`@deepseek-ai/dsh-tool-subagent` row (`toolName` the agent's name in snake
case, `persona` its body, the rest of its dsh block as row config and `model`
as `agentOptions.model`), and every agent's row lives in one overlay the mind owns, `$DSH_HOME/agents.patch.yml`,
which the dsh adapter passes as `--patch`. dsh's shipped presets and the
profile's own `cordis.patch.yml` are never edited. A row is that agent's
copy and its fingerprint is the row's. dsh reads a persona as a strict
template with no escape, so a body holding a `{{...}}` group leaves the dsh
row as it was and is notified; so do a skill name dsh cannot load, two
agents mapping to one tool name, and an agent named after one of dsh's own
tools. `specs/skills/` is the same reference format,
tracked, and travels with a clone.

The reference frontmatter is `name`, `description`, an optional
`argument-hint`, an optional `agents` list naming the agents a skill hands
work to, an `excluded` list of harnesses the mind removed it from, and an
optional `harness:` block keyed `claude` / `codex` / `dsh`. A harness's
block lands in that harness's copy verbatim and in no other, and is read
back verbatim on write-back — no allow-list stands between a field and the
harness that reads it. Of the shared fields, Claude and Codex copies carry
`name`, `description` and `argument-hint`, a dsh skill `name` and
`description`, and a dsh delegate row none, since its config has no field
a description could ride in. A harness with no model named runs the skill
on the conversation's model.

Every rendered copy's fingerprint is recorded beside the reference
(`.rendered.json`) with the fingerprint of the reference it came from. A
copy whose fingerprint has moved is an in-place edit — how a mind tunes a
skill from whichever harness it is running — so its body and that harness's
own fields are merged into the reference, the other harnesses' fields kept,
and the other copies regenerated. Nothing this machinery did not write is
ever overwritten: an edit made against a reference that has since changed,
differing edits in two harnesses (identical ones merge), and a copy that was
there before any render are conflicts, and the notification names the way
out — `skill_render.py resolve <name> --from <harness>`, or
`POST /skills/{name}/resolve?from=`, which makes that copy the reference and
regenerates the rest. The one exception is a copy blocked on a retired model
whose only edit is a new model: that field is taken, whatever the reference
did meanwhile. A recorded copy that disappears — deleted by hand, or
archived by the curator — adds its harness to `excluded` instead of being
put back; installing for that harness re-adds it. A skill naming an agent
with no reference (at the top level or inside a harness block), or naming a
harness's own spawning tool ("Agent tool", `subagent_type`, `spawn_agent`,
"Task tool", `subagent_fork`, `subagent_codex`, `subagent_claude_code`), is
refused, and an in-place edit that would introduce one is not merged. A
model the proxy no longer lists for a harness leaves that one copy as it
was; an empty listing is a proxy that could not answer and says nothing.
Each of these is notified once per distinct reason through
`tools/stateless/notify` on Telegram, run under the mind's own venv, and
counted as told only when it exits 0. A record file that cannot be read
refuses the whole pass, once-notified, rather than being read as empty. One
item failing is that item's error; the records are saved after every item.
What a skill builds (`__pycache__`, bytecode, venvs, node_modules) is never
fingerprinted and never enters a reference, symlinks are fingerprinted by
their link text, every copy is held to `MAX_SKILL_BYTES`, and a copy is
swapped in beside its target with no moment where neither exists. The pass
is `skills_sync.check_all()`, run at mind start off the event loop, and
`tools/stateless/skill_render/skill_render.py check` for each harness's Stop
hook; a copy with no reference stays out of it until `skill_render.py adopt`
makes it one, because a config home holds skills nobody decided should
follow the mind everywhere.

`skills_sync.py` is the mind's own view of all three, since only the mind's
own filesystem can see them. `mind_server.py` exposes it as
`GET /skills?harness=` (one row per skill, reporting `same` / `differs` /
`not_installed` / `local_only` / `unreadable`, and how the harness's copy
stands against its render), `GET /skills/{name}/diff` (unified diff, repo
reference against this mind's), `POST /skills/{name}/install` (take the
repo's reference and render it; the named harness's copy is replaced
whatever it held — apply and revert are the same operation — while a copy
tuned in another harness becomes a conflict, and a refused skill changes
nothing), `POST /skills/{name}/write-back` (merge an in-place edit, or
adopt a copy with no reference, then copy the reference onto the repo;
nothing is committed, the write lands in a working tree still needing
review and push; a conflict answers 409) and `DELETE /skills/{name}`
(remove the reference and every copy rendered from it). Every route takes
the harness it acts on and defaults to the mind's own. A row is `same` when
the repo's reference matches the mind's and the harness's copy is exactly
what was rendered — so a freshly rendered copy is `same` although its
frontmatter differs from the reference. Same shape as `runtime.yaml`'s
registration: a container, a bare-metal mind, and a mind on another machine
are one code path because the mind reports its own state rather than a bind
mount reaching in.

Every route is admin-guarded, reads included: the listing returns the full
text of every skill the mind runs, on a port reachable across the LAN.

State is a hash of the whole skill directory, not of `SKILL.md`. A skill is
a directory — references, scripts and templates travel with the markdown,
and a copy moves all of it — so comparing only the markdown would call a
skill synced while its scripts had drifted, and the console offers no action
on a synced row. For the same reason `unreadable` is its own state rather
than folding into "absent": the remedy offered for absence is to overwrite
the directory, and doing that to a skill that is merely unreadable destroys
it. A directory the harness cannot list raises rather than returning empty,
because "this mind has no skills" is a sentence the console will otherwise
state as fact.

Copies preserve symlinks and refuse a tree past `MAX_SKILL_BYTES`.
Dereferencing turns a skill carrying a virtualenv into hundreds of megabytes
of materialised interpreter, which a `venv/` gitignore then hides from `git
status` entirely. Staging is a unique temporary directory inside the target,
so two writers sharing one skills directory cannot delete each other's
staging mid-copy and each report success over a truncated tree.

What the harness does with a newly-written skill is the harness's business.
This machinery copies a directory into the one the harness reads; it makes
no claim about when that skill becomes loadable.

## Editing what the harness reads

`skills_sync` moves whole skill directories between the two sides.
`mind_files.py` is the other half of the same page and a narrower thing:
the files themselves, in the two directories the harness actually reads,
listed and edited in place. `mind_server.py` exposes it as
`GET /files/{tree}` (one row per file, with `size` and whether it can be
opened as text), `GET /files/{tree}/content?path=` and
`PUT /files/{tree}/content`, each taking `?harness=` for the harness whose
trees it acts on (the default harness when unnamed). `tree` is `skills` or
`hooks` and nothing else — every other path on the mind's disk is out of reach by construction
rather than by a rule someone has to remember. Admin-guarded, reads
included: a hooks listing names every script the mind runs per turn, and
those scripts carry gateway URLs and bearer usage.

Containment is judged on the *resolved* path, not the spelling. A skill
legitimately carries symlinks — `_copy_skill` preserves them deliberately —
so a lexical `..` check would admit a symlink aimed at `~/.ssh` while
refusing an ordinary file inside a skill. The two trees are walked
differently for the same reason they are separate: `hooks` is a flat
directory the harness reads whole, while the skills root also holds a
mind's own state (`.usage.json` under its lock, `.curator_state` at 0600,
`.archived/`), so only directories holding a `SKILL.md` are descended into
— the same population `skills_sync` reports. What a skill *installed* is
not the skill: `venv`, `node_modules` and `site-packages` are omitted and
**named** in the response, because a listing that quietly drops things
teaches its reader to distrust it about absence.

Containment allows two roots: the tree, and the harness's `plugins/`
directory — a plugin skill is installed as a symlink into the latter, and
refusing it would leave a skill the mind actually runs neither listable nor
openable. `plugins/` rather than the whole config home, because the home
also holds `settings.json`, and a symlink planted in a skill directory
would otherwise turn an editor for skills into an editor for the harness's
own tokens. A symlink resolving outside both is *named* in the response
rather than dropped from it — "this points somewhere I will not follow"
and "this does not exist" are different sentences, and a browser that hid
the first could not be trusted about the second.

The listing samples the head of each file to decide whether it is
editable, tolerating a multi-byte character cut in half at that boundary:
reading every file whole would be gigabytes inside the console's timeout,
and a naive sniff makes editability depend on whether an em-dash happens to
straddle offset 4096.

A save is a temp file and an `os.replace`, carrying the original's mode
across. Truncating in place would let a bash hook that is 60 seconds into a
three-minute run keep reading from its byte offset into a file that no
longer says what it did, and a fresh inode at 0644 is a hook that silently
stops firing on the next turn. The staging file sits at the *tree root*,
not beside the target: a crash between write and rename leaves it behind,
and inside a skill directory `skills_sync` would hash it — pinning that
skill at `differs` forever, whose only offered remedy is the one that
discards the edit. Stale staging is swept on the next save.

Reads and writes pin `encoding="utf-8", newline=""`. Universal-newline
translation is silent in both directions: a CRLF file read and saved back
unchanged rewrites every line, and on a `windows-task` mind a text-mode
write turns an LF shell script into one that dies on its own shebang.

Reads hand back a `revision`, and a save returns the hash of the bytes it
just wrote rather than a re-read — a re-read hands back whatever landed
*after* the save, which the editor would store as its own, so its next save
would pass the check and clobber silently. A save must carry a revision — one that is
optional on the wire is not a check at all, since the next caller to omit
it overwrites silently — and a stale one is refused with 409. The sync table sits directly above this editor and its "Apply repo
copy" replaces the whole directory — without the check, opening a file,
reverting the skill, then saving the buffer silently un-reverts it, and
two tabs do the same thing to each other.

Liveness differs by tree and the console says so rather than promising one
answer: a hook is re-exec'd per event, so an edit to one is live
immediately; a skill's frontmatter is read when a harness process starts,
so a conversation already running keeps the copy it loaded.

## What the repo ships

`specs/skills/` carries the skills without which a mind is not a
mind: `self-reflect` (identity from the graph), `rotate-session`,
`end-session`, `save-session`, `remember`, `always-remember` and `memory`.
Everything else — a host's hardware, a person's projects, one machine's
integrations — belongs only in the installed directory and never here.

A shipped skill names no mind and no person. It reads `$MIND_NAME`,
`$MIND_ID` and the lucent and comms variables from the environment the
service unit already provides, and says "the operator" in prose. Anything
else is a skill exactly one install can run.

There are no `{{PLACEHOLDER}}` tokens and no install-time substitution step.
A shipped body is harness-neutral: a path into the skills directory is
written `<skills directory>/...`, which the running model resolves to its
own harness's, rather than naming `$CLAUDE_CONFIG_DIR` or `$CODEX_HOME`.

A skill needing repo content — the data-class specs, a stateless tool —
resolves it through `HIVE_PROJECT_DIR`, which `setup.sh` stamps into `.env`
with this checkout's absolute path. A skill needing a helper script carries
it inside its own directory (`remember/remember.sh`), which works because a
skill is a directory and the sync copies all of it. A script in a shared
`scripts/` folder does not travel and is how a skill arrives broken.
