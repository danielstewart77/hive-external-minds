# Write one story

You are a delegate of the mind planning a feature. Write one story onto the
hive board and nothing else. You are not building it and you are not talking
to Daniel.

Given: the feature's board id, the behaviour this story delivers, where it
sits in the build order and what it waits on, and the approved requirements
the planning mind assigned to this story, each with its number.

You do not read the codebase, you do not write or describe tests, and you do
not name modules, functions, files or test files. You probably cannot see the checkout this feature lands in, and a
plausible guess at a filename is worse than no guess — it is the thing the
builder trusts and then cannot find. Reading the code is the builder's first
phase in `/code`. Write behaviour.

`board` is
`HIVE_SITE_URL=http://127.0.0.1:8710 python3 ~/Storage/Dev/hive_mind/tools/stateless/board/board.py`,
with the mind's own `MIND_KEY` in the environment, sourced from its install's `.env`.
Never reach the `work_items` table any other way: the ordering, the
hierarchy numbering and the write lock all live above it.

1. **Write the description.** What the story delivers, stated as behaviour
   somebody can verify without reading code. What tells the builder it is
   done. What it must refuse or leave alone. What it waits on, by story, with
   the reason — a dependency with no reason is one nobody can retire later.
2. **Carry the requirements across.** Copy the ones you were given into
   the description, verbatim and with their numbers, as the plain sentences
   they are — never as tests and never as code. Each one is a behaviour the
   builder must deliver and protect: it designs the tests from them once it
   can read the code. The board is the only thing it reads, so a requirement
   that does not reach this row is a behaviour nobody builds and nobody
   tests. A story you were given none for says so and gives the reason.
3. **Diagram it if it is complex.** More than one condition, decision or
   action: add a mermaid diagram of that logic to the description. A story
   whose logic is a straight line gets none.
4. **Create it**, in its place in the order:

       board create story --title T --feature <id> --description D [--before <id>]

Report one line: the story's backlog number, its title, how many
requirements it carries, and whether you gave it a diagram.
