# Failed turns, overflow and rotation

## Failed turns, overflow and rotation

The rotation check runs after every turn, failed ones included. Claude runs
it on `StopFailure` as well as `Stop`. Codex fires Stop only on a completed
turn, so the codex adapter runs the check itself after either failure exit —
`turn.failed`, or a process that ends with no turn — invoking the command
registered under `[[hooks.Stop]]` in `CODEX_HOME/config.toml`
(`_rotation_check_command`) with a Stop-shaped payload carrying
`stop_reason: "error"` and the error code.

An overflow is coded `CONTEXT_WINDOW_EXCEEDED` on the result event whatever
words the harness used (`context_overflow.py`, dsh's own classifier plus the
Claude CLI's "Prompt is too long"): `claude_cli.classify_result` on the
stream-json path, the codex adapter on its failure exits, the dsh adapter on
the turn report. The gateway owns that turn — it rotates and re-sends the
message — so the rotation check skips it. A dsh goal run that stops because
its Stop hook answered rotate comes back as `stop_reason: "rotation_needed"`,
not an error, with `rotation_needed: true` and the report's `goal`
(objective and rounds left) for the gateway to re-dispatch.

A handover replaces the conversation, so a rotation the old one had staged
must not fire on the next typed message: the gateway calls
`DELETE /sessions/{id}/rotation-marker?conversation_id=<old id>`, behind the
session guard, which removes that conversation's
`data/auto-remember/rotation-staged-<id>.json` and nothing else — its
re-entrancy lock may still be held by a composing hook — and answers 204
whether there was one or not. An arm carries `started_at`, the epoch of the
transcript's first entry, so the gateway can refuse the arm of a hook that
measured a conversation a rotation has since replaced.

The checks report each turn to `POST /sessions/context` with the size, how
it was arrived at (`usage` from the turn's last call, `estimated`, or
`none`), the threshold, the window, the model, whether the history holds
images and the conversation id.

A rotation mints a new harness conversation id and writes it onto the same
session row. The session id is permanent, so a stored hive-comms session id
stays valid across every rotation and an application holding one has nothing
to follow. It used to: a chat rotation retired the row and minted a
successor, and the retired id kept answering an empty 200 stream on
`POST /message` — a mind that reads as having nothing to say rather than as
an error. The only thing that invalidates a stored id now is the
conversation being ended, which removes the row.
