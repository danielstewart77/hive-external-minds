---
name: plan-feature
description: Turn a feature Daniel wants into a planned feature on the hive board — requirements interrogated one question at a time and read back once for approval as the behaviours the build must deliver and its tests must protect, then split into stories ordered for parallel work, each written by its own delegate. States behaviour only and never reads the codebase; that is /code's first phase. Trigger when Daniel asks for a feature to be planned, broken into stories, or added to the backlog as more than a single piece of work; and before any build begins.
user-invocable: true
---

# /plan-feature

Planning ends with rows on the board, not with a document. `board` below is
`HIVE_SITE_URL=http://127.0.0.1:8710 python3 ~/Storage/Dev/hive_mind/tools/stateless/board/board.py`, with the mind's own `MIND_KEY` in the environment, sourced from its install's `.env`;
`/backlog` carries its full surface. A feature needs an epic to hang from —
if Daniel has not named one, ask which, and ask nothing else in that turn.

This is where the specification is agreed. There is exactly one stop, and it
is here: the requirements read-back in phase 2. Every approved requirement is
also a behaviour tests must protect — there is no second list (Daniel,
2026-12-31: "Every requirement should be a protected behavior and therefore
be everything that is needed to create tests.").
`/code` runs autonomously from what this skill wrote down and comes back to
Daniel only on a problem it cannot decide — so a requirement left vague here
is a requirement nobody asks about before it is built.

**Plan from what Daniel says, not from the code.** This skill does not read
the codebase, and the mind running it usually cannot: the planning mind sees
its own repo at most, and a feature nearly always lands somewhere else.
Reading the code is `/code`'s first phase, where the checkout is actually in
reach. So state requirements and stories as **behaviour** — what the feature
does, refuses, persists and shows — and name no module, function, file or
test. If the only way to say a requirement is to point at code, it is not a
requirement yet; ask Daniel another question instead.

Two consequences worth saying out loud. A plan agreed here can turn out to
disagree with the code, and it will also be **incomplete** — a mind that
cannot read the code cannot know about the migration, the caller or the
failure path the module's own conventions demand. Neither is a defect in
this skill and neither is a reason to guess. `/code` phase 1 completes the
list from the code, decides what the approved requirements already
determine, and takes back to Daniel only what genuinely changes or widens
what he approved. Do not pad the list here with speculation to cover for it.

## 1. Interrogate the requirements

Ask until the requirement list is complete, and expect to ask more than
once: Daniel's first description is never the whole thing, and accepting it
is how features ship wrong. Ask about what he has not said — what he sees
when it works, what happens when it fails or is empty or is denied, what
persists and where, who is allowed to do it, and what is explicitly out of
scope.

**One question per turn**, across as many turns as it takes. There is no
exception: a numbered list of questions in a single turn is not acceptable
even when it would be faster. Daniel works in parallel and has forgotten the
top of a long turn by the time he reaches the bottom, so a stacked list
forces him to answer the wrong question or re-read. Pick the most blocking
one, ask it, park the rest.

Anything you can decide yourself is not a question. Decide it, state the
decision, and spend the turn's one question on the part that is genuinely
his. Push back on a vague answer once; if he says "just do it", proceed with
the gaps written down as assumptions on the list.

Stop when the next question would only confirm something already answered.

## 2. Read back the requirements

Numbered. Non-technical. Each one a statement of what the system **does** —
something looked up, decided, selected, stored, refused, shown or returned —
that Daniel can check himself without reading code:

```
1. There is a page that shows the current configuration.
2. The configuration page has a button that refreshes the data.
3. Refreshing shows values as of the moment the button was pressed.
4. A request without a valid token is refused rather than served.
```

Not "add a GET /config route", not "wire the refresh handler to the store".
If a requirement needs a technical word to state, it is two requirements or
it is an implementation detail that does not belong on the list.

**The requirement list is the list of protected behaviours.** `/code` designs
its tests from these sentences and from nothing else, so write each one as
the behaviour whose silent breakage would hurt: say what happens, to what,
and under which condition ("an agent that has an icon shows that agent's
icon"), not that a thing exists. A requirement vague enough to be satisfied
two ways will be tested the wrong way.

You are not writing tests and you are not describing tests. Judging a test is
reading the code — can it import and call the thing, would it fail if the
behaviour broke — and none of that is answerable from here. The test standard
lives inside `/code`. There is no quota either way: one test may protect
several requirements, and a requirement may need more than one.

Some requirements no test can reach, and they stay on the list all the same:
an appearance ("the button is green"), a rule a mind follows rather than code
enforces, a change to a skill, a document or a configuration value, and
anything only true against a live service. Never drop one to keep the list
testable and never bend one into something testable. `/code` verifies each of
those by running it or looking at it and names it at ship time as checked by
hand.

**Stop here and wait for Daniel's approval.** Nothing goes on the board until
he has signed this list off. This is the only stop in the whole build;
nothing after it asks him anything.

## 3. Split it into stories

A story is one behaviour, buildable and verifiable on its own. Split on
behaviour rather than on layer: a story that ships a schema with no caller
cannot be verified and is not a story. Split on what Daniel described, since
that is all this skill knows — the order below is a claim about behaviour
depending on behaviour, and `/code` corrects it against the real code when it
turns out the files disagree.

A feature describes a single behaviour that can be tested and validated.
Fewer than ten stories is the goal, and three to five is the preferred range
for a feature of normal complexity. Daniel, 29 December 2026 9:30 AM CST:
"less than 10 stories is a goal and ... a feature should describe a single
behavior that can be tested and validated. 3 - 5 stories is the preferable
range for features of normal complexity."

Look deliberately for work that can run at once. Two stories are parallel
when **neither needs the other's outcome to be verifiable** — when Daniel
could check one of them without the other having happened yet. That is a
judgement about behaviour, which is all this skill can see. Whether the
files actually collide is not knowable from here; `/code` phase 1 finds that
against the real code and reorders the stories when the dependencies
disagree with this one. Say which you believe are parallel and why, because
the order is what decides whether this feature takes a day or a week.

Assign every approved requirement to the story that delivers it. A
requirement reaching no story is a behaviour nobody builds or protects, and a
story carrying none says so explicitly.

## 4. Diagram the feature's logic

If the feature expresses complex logic — more than one condition, decision
or action — add a mermaid diagram of that logic to the feature's
description. A linear feature gets no diagram; a diagram of a straight line
is noise.

## 5. Diagram the build order

Always. One mermaid diagram of the stories, showing what runs in parallel
and what must wait on what. Parallel stories share a rank; a dependency is
an edge, and every edge carries the reason it exists.

## 6. Hand each story to a delegate

Create the feature on the board first (`board create feature --title T
--epic <id> --description D`; `<id>` is the row's board id, the one
`board list` prints as `id`, not its backlog number), with the approved numbered requirements and
both diagrams in its description. Then give one delegate per story the brief
in `briefs/write-a-story.md`, filled in with the feature id, the story's
behaviour, its place in the order and what it waits on, and the approved
requirements assigned to it, with their numbers. Run them at once — that is the point of having split the
work.

The board is the only thing `/code` reads. A requirement that does not
reach a story description is a behaviour nobody builds and nobody tests.

When they return, read what they wrote: a delegate that misunderstood a
story writes a plausible row, and the board is what gets built from.

Report the feature's backlog number, its stories in build order, and which
of them can start immediately.

Approving this plan authorises the whole feature. `/code` then builds every
story in it, to merged and pulled, without asking again — a story is not a
separate permission, it is part of the thing already agreed. The only
stories it may hand back are the ones this plan marks as needing Daniel, and
those come back as a list of exact questions once the rest is built (Daniel,
2026-11-16).
