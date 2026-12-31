# The gateway authenticates itself to this mind

## The gateway authenticates itself to this mind

Every call hive-comms makes to this mind's session surface carries a
credential this mind can check, and it is made from this mind's one key: HMAC-SHA256
of a fixed label under the key (`mind_key.gateway_credential`), as hex. One
way, so it cannot be turned back into the key, and not the fingerprint the
services keep to recognise the key. The gateway works it out when it sees the
key (a registration made with it, a key being replaced) and keeps only that
value, never the key; the mind works out the same value from the key it holds
on every request and compares. There is no second secret: no `session_token`
file is made, read or mounted, `MIND_SESSION_TOKEN` is not read, and a file
left by an older build is deleted at start. Replacing the key replaces this
with it, and the old value is refused on the next call with no step by a
person. The gateway presents it to nobody else and strips it from every mind
listing.

The mind's own key is the only other credential this path accepts, so the
console or the operator can reach a wedged session or attach to a wedged pane
directly. There is no hive-wide administrator key on a mind: none is held,
presented or accepted, and a mind whose key the gateway refuses is refused.
It unlocks `PATCH /runtime`, the skills write-back and the file editor.

The configuration routes (settings, files, skills, tokens, models, host
status, symbols) accept exactly two callers: the gateway, by the session
credential, and this mind itself, by its own key. This deliberately reverses
the earlier rule that the session credential was not accepted there. Reason:
the credential is held only by the gateway and this mind and opens no other
mind, and a person's change reaches the mind through the gateway, which decides
who may make it. The owner's key sent straight to every mind, which the mind
had to check by asking the gateway, is gone: a person's key or an operator
mind's key sent directly is a plain 401 and nobody is asked. A mind with no key
of its own has no gateway credential either, so it answers every caller 503,
never open.

**What "its own" does and does not cover.** What the gateway shows is made from the mind's key and is per mind, so
one lifted off a kid's Windows box authenticates to that box alone. The key is
per mind too, so a compromised mind holds nothing that opens another mind's
session surface.

DECIDED 2026-11-18, Daniel: "There is no such thing as settings keys. There's
no extra keys. A mind has a singular key ... We will not create any new types
of keys ever again. A mind has a key and that is it." Who may open and change a
mind's settings is decided at the console, by the account of the person signed
in; "a key is for a mind to get access to a resource, not for a user to do
something."

One middleware guards every `/sessions` HTTP route rather than a decorator per
route, so a session route added later cannot ship open by being forgotten, and
`DELETE /sessions/{id}` matters as much as the message route. It reads
`scope["path"]`, not `request.url.path`: Starlette builds that URL from the
*Host header* and re-splits it, so a Host carrying a `/` or a `#` moves the
route out of `.path` while the router — which reads the scope — still matches
it. Credentials compare as **bytes**, because `compare_digest` raises
`TypeError` on a `str` holding anything outside ASCII, and on the WebSocket
handshake that 500 reaches the gateway as "this mind has no terminal route".

The terminal attach is checked before the socket is accepted and refuses with
a real **401** through the ASGI denial-response extension. A pre-accept
`close()` presents as HTTP 403, which is also what a mind with no pty route
answers — so the gateway would read a refused credential as a missing route
and send the operator off to rebuild an image. It closes the tile on **4416**
for the same reason, distinct from 4415. A browser attaching directly has only
the subprotocol to carry a credential, so the handshake echoes the offered
subprotocol back: a browser that offers one and gets a response carrying none
fails the handshake outright.

**A mind that cannot establish its credential refuses with 503 rather than
serving open.** An unreadable token file is not an absent one — folding the two
together is how a mind serves every session route, `attach-pty` among them,
open to the LAN while the gateway goes on presenting a token nobody checks and
every surface stays green. The transitional state the rollout needs comes from
minds still running code with no notion of a credential, which is what makes
deploying the code to a mind the act that flips it, one machine at a time.
A rejected registration therefore retries at the slow heartbeat cadence
instead of stopping: that registration is the only channel by which the
gateway learns what the mind now demands back.

A refusal is reported as a refusal on every path. A 401 or 503 from a mind is
never folded into the shape that means something else — a mind that is down, a
mind with nothing to release, a mind holding no live terminal, a mind offering
no models — because three of those are remedies applied to the wrong machine.
A refused release in particular aborts a cross-surface adoption rather than
retargeting ownership over a harness that is still running, which would put two
processes on one transcript.
