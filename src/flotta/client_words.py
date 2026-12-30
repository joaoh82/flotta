"""What a client's people are told when an agent fails (FLOTTA-332).

An error is written for whoever runs the agent: it names the model, the budget,
the provider, and says to add credits. A client's person was once shown one
word for word, in the middle of a conversation. So **no error's own text reaches
a client's people**, whatever it says: they are told it did not finish, and, in
two cases that change what they can do, which. The agency reads the reason on
the run, which keeps it whole.

An allowlist and not a scrubber: a new error is hidden until it is named here.
"""

from __future__ import annotations

import json
from typing import Any

from flotta.budgets import says_used_up

NOT_FINISHED = "The agent couldn't finish this. Please try again in a moment."
ALLOWANCE_REACHED = "This month's allowance was reached."
NOT_REACHED = "The agent can't be reached just now. Please try again in a moment."
PAUSED = "The agent is paused just now."

#: `error_surface.code` for a turn a used-up budget stopped. The web app words it.
ALLOWANCE_CODE = "allowance_reached"
#: Hermes's codes a client is helped by: for this one, a new conversation works.
_CODES_KEPT = frozenset({"upstream_blocked"})

#: Events that carry an agent's troubles and nothing a client's page shows.
_EVENTS_WITHHELD = frozenset(
    {
        "error",
        "status.update",
        "notification.show",
        "notification.clear",
        "billing.step_up.verification",
    }
)
#: JSON-RPC errors whose words are the protocol's own: no such method, no such session.
_RPC_ERRORS_KEPT = frozenset({-32601, 4007})
#: What a stored message says of a failed turn, beside its words.
_FAILURE_METADATA = ("error", "error_surface")

#: What `flotta-agent` (adapters/flotta-python, `FAILED`) writes in a thread before
#: a failed run's error. It is said again each time the conversation is opened.
FAILED_RUN_MARK = "[the run failed]"

#: One of these is in every frame there is anything to do to, so the rest,
#: which is nearly all of them, are not parsed.
_NEEDLES = (
    '"message.complete"',
    '"error',
    '"display_metadata"',
    FAILED_RUN_MARK,
    *(f'"{e}"' for e in _EVENTS_WITHHELD),
)

#: The run states whose output is the agent's own words, or not written yet.
_OUTPUT_SHOWN = frozenset({"done", "pending", "running"})


def run_output(status: str, output: str | None) -> str | None:
    """A run's output as a client's people read it: the agent's reply, never an error."""
    return output if status in _OUTPUT_SHOWN else None


def refusal(status: int) -> str:
    """Why the door did not open a conversation."""
    return PAUSED if status == 402 else NOT_REACHED


def frame(raw: str) -> str | None:
    """A frame for a client's socket, with no error's own text; None to send nothing."""
    if not any(needle in raw for needle in _NEEDLES):
        return raw
    try:
        parsed = json.loads(raw)
    except ValueError:
        return raw
    if not isinstance(parsed, dict):
        return raw
    if parsed.get("method") == "event":
        return _event(raw, parsed)
    if "method" not in parsed:
        return _answer(raw, parsed)
    return raw


def _event(raw: str, parsed: dict[str, Any]) -> str | None:
    params = parsed.get("params")
    if not isinstance(params, dict):
        return raw
    if params.get("type") in _EVENTS_WITHHELD:
        return None
    if params.get("type") != "message.complete":
        return raw
    payload = params.get("payload")
    payload = payload if isinstance(payload, dict) else {}
    status = payload.get("status")
    if status in (None, "complete"):
        return raw
    said = {"text": NOT_FINISHED, "status": status}
    surface = payload.get("error_surface")
    code = surface.get("code") if isinstance(surface, dict) else None
    if says_used_up(str(payload.get("text") or "")):
        said |= {"text": ALLOWANCE_REACHED, "error_surface": {"code": ALLOWANCE_CODE}}
    elif isinstance(code, str) and code in _CODES_KEPT:
        said["error_surface"] = {"code": code}
    return json.dumps({**parsed, "params": {**params, "payload": said}})


def _without_error(failed: dict[str, Any]) -> dict[str, Any]:
    """A failure Hermes kept, without its words. It keeps the code the live end of
    the turn had, so a page opened later knows as much: whether carrying on could
    help (FLOTTA-337)."""
    kept = {k: v for k, v in failed.items() if k not in _FAILURE_METADATA}
    surface = failed.get("error_surface")
    code = surface.get("code") if isinstance(surface, dict) else None
    if says_used_up(str(failed.get("error") or "")):
        kept["error_surface"] = {"code": ALLOWANCE_CODE}
    elif isinstance(code, str) and code in _CODES_KEPT:
        kept["error_surface"] = {"code": code}
    return kept


def _answer(raw: str, parsed: dict[str, Any]) -> str:
    error = parsed.get("error")
    if error is not None:
        code = error.get("code") if isinstance(error, dict) else None
        if code in _RPC_ERRORS_KEPT:
            return raw
        return json.dumps({**parsed, "error": {"code": code, "message": NOT_FINISHED}})
    result = parsed.get("result")
    changed = False
    # Hermes's account of a turn that failed while nobody was connected.
    inflight = result.get("inflight") if isinstance(result, dict) else None
    if isinstance(inflight, dict) and any(key in inflight for key in _FAILURE_METADATA):
        result["inflight"] = _without_error(inflight)
        changed = True
    messages = result.get("messages") if isinstance(result, dict) else None
    for message in messages if isinstance(messages, list) else []:
        if not isinstance(message, dict):
            continue
        said = message.get("text")
        if (
            message.get("role") == "assistant"
            and isinstance(said, str)
            and said.startswith(FAILED_RUN_MARK)
        ):
            message["text"] = ALLOWANCE_REACHED if says_used_up(said) else NOT_FINISHED
            changed = True
        about = message.get("display_metadata")
        if isinstance(about, dict) and any(key in about for key in _FAILURE_METADATA):
            message["display_metadata"] = _without_error(about)
            changed = True
    return json.dumps(parsed) if changed else raw
