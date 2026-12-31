"""Harness adapters. The mind server loads every one of them side by side."""


def chat_surface(surface: str | None) -> str:
    """The surface a chat process serves, as its ``HIVE_SURFACE``.

    ``surface`` is the raw address the gateway names on every spawn
    (``telegram:<uuid>``, ``discord:<uuid>``, ``web``, ...); the label is its
    prefix. The process's hooks read it: the per-turn context tells the model
    where a message arrived, and the context report names it, since the
    gateway learns a harness's own overhead only from the surface a
    conversation opened in.

    A chat process is never ``terminal``, whatever the row's surface says: a
    conversation a pane holds is also answered by chat processes (the
    console's message route, a model change), and every hook reads
    ``terminal`` as "I am inside a pane" — staging a pane's rotation that no
    pane will fire, ledgering turns the chat path already ledgers, and
    teaching the gateway a pane's overhead from a process. Those processes
    serve the console.
    """
    named = str(surface or "").split(":", 1)[0].strip()
    return "console" if named in ("terminal", "web") else named
