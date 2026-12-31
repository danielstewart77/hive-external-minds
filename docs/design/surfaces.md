# Surfaces, claims and tokens

## The surfaces are not in this repo

The Telegram and Discord bots live in `hive-surfaces`, a package every
mind installs from hive-mind (`modules/hive-surfaces`) at a named version. Three unrelated implementations of the
same two bots existed before it — this pair, the older one the containerised
minds ran, and hermes' own — so a feature had to be written up to three times
and in practice was written once while the other two drifted.

Nothing in them was ever mind-specific: they talk to the gateway named by
`COMMS_URL` and read their own tokens from the environment. What differs per
install is configuration and registered commands, not code. The launcher hands
the core the fields it reads (`_configure_surfaces`) before any surface starts,
because the core's defaults authorize nobody on purpose — a host that skips
that call gets bots that refuse every message rather than ones that answer
everyone's. A mind with a command no other mind has calls
`hive_surfaces.register_command` before the surface is built; registering
afterwards raises, since a dropped registration leaves the command in neither
the slash menu nor the handler table.

The version is named in one line of `requirements.txt`, from hive-mind, never
a moving branch. Moving a mind to a newer surfaces version is editing that line
and running `scripts/upgrade-surfaces.sh` (or a plain `pip install -r
requirements.txt`): the version changes with each release, so pip sees it.
Until the hive-mind tag exists the line names a branch commit, and says so.

What the host hands over is a whole `SurfaceConfig`, not keywords: given one,
`configure` installs it entire. Keywords alone change only the fields they
name, which is what a second call wants — a host that configured its
allow-lists at boot and later names a model must not have that call blank the
allow-list back to authorizing nobody. The fields the core cannot derive for
itself are the two directories (`photo_dir`, `state_dir` — a path relative to
the package is inside site-packages, which the next reinstall wipes along with
every single-use picker claim) and `models_catalog`, the coroutine `/models`
reads, since the catalog is relayed from this host's inference proxy by a
module no surface could declare as a dependency.

`mind_server.py` is pure spawn/IO — **no prompt composition in the mind**.
hive-comms composes the system prompt (soul from the KG + decay-weighted
recent + session-memory carry-forward) and ships it as
`system_prompt_blocks` in the dispatch payload; the mind passes it straight
to the harness. Standing rules and contextual memory ride in per turn via
UserPromptSubmit hooks configured at the harness user-config level.

## Who a bot answers: the surface claim

The YAML allow-lists handed to `SurfaceConfig` are the fallback, not the
authority. Who a bot answers is a *claim* held by the gateway, one per surface
per mind: a mind holding a Telegram bot and a Discord bot has two, each made by
sending a phrase to that bot. `_install_claim_resolvers` in the launcher builds
a `surface_claim.ClaimResolver(COMMS_URL, COMMS_BEARER_TOKEN, MIND_ID, surface)`
for `telegram` and `discord` and installs each into the core; only the host
knows its gateway and its own mind id, so the host builds them. A host with no
`COMMS_URL` or no `MIND_ID` installs none, logs a warning, and the surfaces fall
back to the allow-lists.

A bot with no claim answers nobody. The deploy that began reading claims would
have left every existing bot refusing its own owner, so the launcher runs
`_adopt_existing_allow_lists` once per start, before any surface: for each
surface whose `config.yaml` allow-list names exactly one person, an *unclaimed*
bot adopts that person as its claim. Only an unclaimed bot adopts, so a later
boot changes nothing, and only a list of exactly one, because guessing which
of several owns the bot is how someone else's bot changes hands in silence.
`already_decided` is the expected answer and is not logged as a failure.
Adoption waits for the gateway rather than asking once: `skippy.service`
declares only `After=network-online.target` and the gateway is a container,
so on a host reboot this mind starts first every time — and a single ask
there is permanent, not transient, because the resolver's fallback expires
and the first read afterwards succeeds with an empty claim, leaving this mind
refusing its own operator for the life of the process. A gateway answering
404 is the exception, given up on after a few asks.

## Cross-surface session pickup

Telegram's `/sessions` lists conversations another surface is holding
(flagged with the listing's `surface_label`); `/switch` adopts one: the mind releases
the terminal (`POST /sessions/{id}/release?surface=terminal` kills the tmux
session and nothing else), ownership retargets, and the stream-json process
respawns with `--resume`. The transcript *is* the handover. The rule
underneath is one live harness process per conversation. Telegram turns
that arrive while a terminal tile is open are mirrored into the attached
socket by `_mirror_turn_to_pty` (a live overlay; tmux can't be told about
bytes it didn't produce).

## A mind sets its own surface token

`hive_surfaces.token_store`, exposed here as admin-guarded `GET` and
`PUT /surface-token`, each taking `?surface=` (`telegram` by default, or
`discord`). The response echoes the surface it answered about, so a console
asking a mind that predates the parameter cannot read a Telegram answer as a
Discord one. The rule about *where* a token goes lives in the core
beside the rule the surfaces read by, since a writer that disagreed with the
reader would store one in a place nothing consults; what belongs to this repo
is the route in front of it.
The console cannot write this itself: the token has to land where *this*
mind's surface will look for it, and that differs by deployment — an edge
mind reads `TELEGRAM_BOT_TOKEN` from its own `.env`, one bot per host, while
the containerised stack runs several surfaces from one image on one machine
and cannot hold several values under one environment name, so each names its
own `TELEGRAM_BOT_TOKEN_KEYRING_KEY` and the token lives in the keyring. The
writer follows the same precedence the surfaces read by, since a writer that
disagreed would store a token in a place nothing consults.

No route returns a token. One that did would put every bot in the hive one
admin credential away from being impersonated, and the operator does not need
the value — they need to know whether the surface has one that works, which
is a question the bot API answers. So the read reports three states: nothing
stored, stored and accepted (named by the bot it authenticates as, so the
operator can see it is the mind they meant), or stored and refused. The last
two are not folded together: one is a token nobody supplied, the other is one
revoked or pasted wrong that is failing on every poll behind a surface that
still looks up.

The write verifies before it stores, and a refusal leaves the working token
in place — the operator pasting a typo has not asked to take the surface
down. A refused *token* answers 400 rather than 401, because the credential
that reached the route was fine and a 401 would send the operator off to
check the key they just used successfully. The `.env` write is a line
substitution through a temporary file and an `os.replace` carrying the
original's mode: a dump would requote every other secret the file holds, a
half-written `.env` is a mind that will not boot, and a fresh inode at 0644
is a mind's secrets readable by anyone on the host. The status read comes off
disk rather than `os.environ`, which is a snapshot from boot and would tell
the operator their write never landed.

Storing a token changes nothing about the running process. The surface read
its token at startup and keeps it until restarted, which the response says
rather than implying otherwise.

## Surface awareness in the harness process

Every harness process is stamped with `HIVE_SURFACE`, and that one variable
is what a reply is shaped against. The mind derives it from the prefix of
the raw `surface` address hive-comms names on the spawn (`telegram:<uuid>`
reads as `telegram`); `spawn_pty` hardcodes `terminal`; an interactive shell gets
`local` from `~/.bashrc`. Two per-mind UserPromptSubmit hooks read it:
`surface_inject.sh` emits the per-turn `<message-surface>` block, and
`prose_reminder.sh` fires the TTS prose rule — skipped on `terminal` and
`local`, applied on the spoken surfaces and when the variable is unset,
because unset is the stricter assumption and a list read aloud is a defect.
