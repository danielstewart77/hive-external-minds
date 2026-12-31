# runtime.yaml, voice, host and symbol routes

## runtime.yaml is read every boot, and written over HTTP

`minds/<name>/runtime.yaml` is the durable truth about a mind; the broker's
`minds` row is a cache of it. `mind_server` re-registers from the file on
every start (`runtime_config.registration_payload` → `POST /broker/minds`,
an upsert on `mind_id`), which is what makes the file authoritative rather
than an install-time artifact. Registration failure is logged, never fatal.
The registration carries `owner:` when the file has one — the user the mind
belongs to, which comms holds keyed by `mind_id`. Comms refuses a mind it has
never seen that names no owner and refuses one naming a different owner than
it holds; a known mind that omits it keeps its owner, so a file predating the
line registers as it did. `setup.sh` requires `--owner`.

`GET /runtime` reports the allowlisted configuration and is admin-guarded like
the write beside it: it once served open to anything that could reach the
port, so every field the allowlist admits was readable by anyone on the LAN,
and the allowlist was the only thing standing between that and the next field
somebody added. `PATCH /runtime` sets
any subset of `default_model`, `harness`, `provider`, `voice` and
`voice_engine` by
rewriting each field's line in place (line substitution, not a YAML
round-trip — a dump would strip the comments). Every field named lands in one
write, so a mind is never left holding a provider that doesn't host the model
beside it, nor one engine's voice under the other. A body naming no model is
no longer refused: a voice is settable without restating a model, and
requiring one is why the console's voice picker could never save on a mind
outside the container stack. The write is guarded
by the credential the gateway presents to this mind (its session credential)
or the mind's own key (`MIND_KEY`, else the old `COMMS_BEARER_TOKEN`), and by
nothing else: a person's key or an operator mind's key sent straight to the
mind is a plain 401 and the mind asks nobody. The same two are accepted by
every configuration route (settings, files, skills, tokens, models, host status
and symbols). Why: the console and operator minds send a change to the gateway,
which decides who may make it and delivers it with that credential; the
credential is held only by the gateway and this mind and opens no other mind,
while the owner's key sent to every mind (which every mind of the same owner
would accept) is what feature 834's review objected to. This reverses the old
rule that the session credential was not accepted on these routes. A mind with
no key of its own still takes a delivery carrying the gateway's valid
credential and answers every other caller 503; a mind that cannot establish the
gateway's credential answers 503 with a plain message, never open. The hive
console uses these two routes for every mind — a container in the stack, a
bare-metal mind here, or a mind on another machine — writing the file first
and the broker row second, so a restart can't undo the edit.

`GET` and `PATCH /runtime/settings` are the same file as a form rather than
a file. `runtime_settings.py` declares the vocabulary — one entry per control,
with its label, its kind, its range and the comment written above a line it
creates — and the routes relay it. A declared schema rather than "every scalar
key in the file", because a file carries a mind's identity and its plumbing
beside its settings, and because a setting the file has no line for yet would
otherwise be unreachable: a dsh mind that never had a `goal_rounds` line would
never get the control that adds one. Which controls appear is decided by the
**harness**, not by what happens to be in the file — only dsh drives a
dispatch as a goal and only dsh enforces a turn timeout, and a control whose
value the runner would ignore is worse than an absent one because nothing on
screen could tell the operator it did nothing. Every value is rendered and
range-checked before anything is written, so one bad field refuses the whole
save rather than landing half of it, and rendering is per kind: `str(False)`
is a string a YAML reader loads as truthy, which would arm the switch the
operator just turned off, and a description holding a bare colon splits its
line into a nested mapping.

`rotation_threshold_percent` is one of those controls, offered to every
harness: the percentage of the conversation model's window at which the
mind's rotation check may begin a handover. Beside the settings the routes
report what it comes to — `rotation_threshold_percent` (the figure in force,
100 when the file has no line), `rotation_policy_error`
(`invalid_runtime_policy` when the line holds something that is not a whole
number from 1 to 100, in which case there is no percentage and no threshold),
`model`, `context_window`, `rotation_threshold_tokens` and
`rotation_threshold_status` (`known`, or `unavailable` when no window is to be
had). The window there is the default model's as the proxy lists it now —
what a new conversation is spawned with — and never the file's own copy,
which would show a threshold for a model the proxy no longer lists. The figure is the percentage alone: the Claude
check still caps a Claude model running without its `[1m]` pin at 140k, so
such a conversation rotates below what the card shows. A saved percentage
reaches a conversation when its process is next spawned with a fresh lookup —
a new conversation, a pane start or a rotation — because the checks read the
threshold their process was started with.

`model_context_window` is reported beside the settings and offered as none of
them. The window belongs to the model, so the inference proxy is the only
thing that knows it; `PATCH /runtime` asks for it and writes it in the same
write as the model, so the panel shows the default model's window without a
call to the proxy. A model whose window cannot be read — the proxy has not
measured it, or did not answer — is refused with 502 and nothing is written:
zero is no window rather than a small one, and the previous model's figure
left in place reports room the conversation does not have. The name is
deliberate: `context_window` on a dsh mind is that profile's serving ceiling,
a different number from a different source.

A write reads the document back before it replaces the file and compares each
value against what was asked for — a folded value keeps its continuation
lines, and a duplicated key has its first occurrence replaced and its last one
read, both of which parse cleanly. The original's mode is carried across the
replace.

`GET /models` is the admin-guarded counterpart the console's picker reads:
`models_api.build_catalog` relays the inference proxy's own listing for this
mind's proxy credential, naming its harness on the request
(`/v1/models?harness=claude`, `codex` or `dsh`) rather than implying it by which
endpoint it asked on — a harness that speaks every wire has no endpoint that
could identify it, and a listing route per harness is how one model ends up
offered to one caller and invisible to another for no reason anybody can see.
Omitting the parameter returns the union, so what the picker offers is exactly
what the mind's key may address and its harness can actually send — no vendor
mapping lives on this side of the call. An unreachable proxy yields an empty
list rather than raising, since the console needs "nothing offered" and
"the mind is down" to read differently. Each row carries the model's
`context_window` and `accepts_images` as the proxy gave them, and
`rotation_threshold_percent`, which is not the proxy's: it is this mind's
own percentage, the same on every row, because the gateway reads the
rotation point off this listing (null when the mind's line is not a
percentage). `accepts_images` is
three-state — true, false, or null when the proxy does not know — because the
gateway treats unknown as text-only only for a conversation known to hold
images.

`harness` lands only with a `default_model` that harness offers, in the same
write: the route asks the proxy's listing for the harness being written and
refuses with 409 — writing nothing — when the model is not in it, and with 400
when no model was named. A default harness beside a model it cannot run is a
mind whose next conversation is refused.

The model itself is never defaulted. A spawn or an `attach-pty` that arrives
without one is refused: comms resolves it per session from the broker row,
and a mind quietly substituting a house favourite is how a wrong model goes
unnoticed for weeks. A rotation carries the conversation's own model
forward — the pty handle remembers what its pane started on — so editing a
mind's default never moves a live conversation. That default is for the next
conversation.

## Which engine speaks a mind, and from which recording

`voice` and `voice_engine` are fields on the mind, travelling the path the
model travels: `runtime.yaml` is the truth, the broker row is the cache every
speaking surface reads. `chatterbox` clones a reference recording; `kokoro`
speaks one of the speech server's own catalogued voices, so `voice` is a clip
filename under the first and a voice name under the second. A mind naming no
engine is spoken by chatterbox, which is what the voice server itself
defaults to.

The engine is a field rather than a URL in each caller's environment because
two engines are two processes with two models, and "which engine" was
otherwise decided by whichever `VOICE_SERVER_URL` a surface happened to hold —
a per-mind setting living in three machines' environments, which is why no
mind's engine was ever changed after install. `hive_surfaces.voice_routing`
reads it off the record instead. A host that configured one voice server
keeps working unchanged: that single URL answers for either engine, because a
host with one server installed is a host where every mind is spoken by it.

A clip filename may begin with an underscore — real recordings do — and may
not contain a separator, since the value arrives over HTTP and is then joined
onto a directory on the voice server's disk. A mind naming a clip that is not
there is refused rather than spoken in the fallback: chatterbox caches the
last reference it was handed, so a silent fallback is a reply in a voice
nobody chose and nobody can notice.

## A mind reports its own machine

`GET /host` (`mind_server.py`, backed by `host_metrics.py`) is the
admin-guarded route the console's dashboard reads for GPU, memory and disk:
a container in the stack, a bare-metal mind here, and a mind on a Windows
box across the LAN are one code path because each mind reports its own host
rather than a bind mount reaching in. Readings are keyed to a **host
identity** (`boot_id`) the console collapses two minds on when they share
one machine — this workstation runs Skippy bare metal and Mordecai in a
container, and the container's `boot_id` matches the host's verbatim, which
is what makes the collapse correct rather than a name-matching guess. A disk
figure read from inside a container is about the image, not the host, and is
reported as such rather than omitted or presented as the host's own. "No
GPU" is reported as one of three distinct states — no device, no probe tool,
or a probe that failed — so a driver that fell over does not read as a
machine that never had a card. The collector never raises: a reading is a
set of states, and "could not tell" is one of them, so a machine merely
lacking a file does not take the whole route down for every mind behind it.
The GPU probe runs with a hard timeout off the event loop, since a wedged
`nvidia-smi` must not stall every session the mind is serving.

## A mind resolves a named function off its own disk

A design session's console page may not propose a test against a function
nobody has looked at, and the console cannot look: it holds no checkout of
anything, and a mind on another machine has no bind mount to offer. So the
mind resolves and reports, the same shape as `/skills`, `/files`, `/models`
and `/host` — a container in the stack, a bare-metal mind here and a mind
across the LAN are one code path. `code_symbols.py` does the parsing;
`mind_server.py` exposes it as admin-guarded `GET /symbols`
(`repo`, `path`, `name`) and `GET /symbols/roots`.

What comes back is the real body, its path, its line span and a fingerprint
of those bytes. The fingerprint is what keeps the snapshot honest later: a
file edited after publication reads as drifted rather than leaving a page
showing old source under a live label.

Resolution is by parse, never by search. A regex for `def name` matches the
word in a docstring, in a comment and in a string, and cannot tell a method
on one class from a method on another. A bare name means module scope —
letting it also match a method would make every `get`, `run` and `handle`
ambiguous in any file holding a class — and `Owner.member` addresses the
method. A name defined twice is reported ambiguous rather than resolved to
whichever came first, because a confident wrong line span is worse than an
honest refusal.

The checkouts it will read are declared in `DESIGN_REPO_ROOTS`, not
discovered: a repository path arriving on an HTTP request is a path
traversal with extra steps, and this route returns file contents.
Containment is judged on the resolved path, so a symlink pointing out of
the declared set is refused rather than followed.

A name that is simply absent comes back as an unresolved answer with a 200.
The console reads a 404 on a route as "this mind predates the API" and
sends the operator off to redeploy; a typo must not produce that sentence.
