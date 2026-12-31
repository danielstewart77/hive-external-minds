#!/usr/bin/env bash
# UserPromptSubmit hook — exec the self-contained Python helper.
# Logic lives in contextual_retrieval.py (next to this file at
# ~/.claude/hooks/).

exec /usr/src/app/.venv/bin/python3 \
    /usr/src/app/minds/stash/hooks/contextual_retrieval.py

# This file names one mind's own path (Stash's), so it is a pinned copy of what she
# runs, kept here so a stray edit shows up in the drift check. It is not a program
# shared by every mind, and no other mind installs it.
