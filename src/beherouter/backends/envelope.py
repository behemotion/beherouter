"""A backend's own beheaxi error envelope, carried as structure.

A beheaxi CLI writes `{"error": {type, title, detail?, code, context?}}` to
stderr under `--json`; a beheaxi MCP server sends the same JSON as its tool
error's text. Flattened to message text, a busy refusal (behesid's admission
limits: `type: busy`, `context.retry_after_s`) read to agents as an outage.
"""

import json
from typing import Any

from ..errors import AxiError, Unavailable, tag

# The only context keys copied from a backend: its capacity signals. A positive
# list, not "CONTEXT_KEYS minus some": `reason` and `status` decide the
# gateway's OWN classification, and `confirmation`, `scope`, the role and
# audience keys describe the gateway's own gates, so a backend sending any of
# them would read to the agent as the gateway saying it. All are client-visible
# (`outcomes.CONTEXT_KEYS`, which holds every key here).
BACKEND_CONTEXT_KEYS = frozenset({"retry_after_s", "limit", "in_flight", "reserved_bytes"})


def parse_envelope(text: str) -> dict[str, Any] | None:
    """The inner `error` object if `text` is a beheaxi envelope, else None."""
    try:
        doc = json.loads(text)
    except (ValueError, RecursionError):
        # RecursionError: deeply nested text from a backend must stay text,
        # not become a gateway `internal`.
        return None
    error = doc.get("error") if isinstance(doc, dict) else None
    if not isinstance(error, dict):
        return None
    code = error.get("code")
    if not isinstance(error.get("type"), str) or not isinstance(code, int) or isinstance(
        code, bool
    ):
        return None
    return error


def error_from_envelope(
    cls: type[AxiError], prefix: str, env: dict[str, Any]
) -> AxiError:
    """`cls`, carrying the envelope's type and its allow-listed context."""
    title = env.get("title") or env["type"]
    detail = env.get("detail")
    message = f"{prefix}: {title}" + (f" ({detail})" if detail else "")
    raw = env.get("context")
    context = (
        {k: v for k, v in raw.items() if k in BACKEND_CONTEXT_KEYS}
        if isinstance(raw, dict)
        else {}
    )
    exc = cls(message, context=context)
    if env["type"] != cls.type_:
        exc.type_ = env["type"]
    # Always tagged: left to `outcomes._untagged`, a backend's own internal
    # (code 1, bare AxiError) or conflict (code 5) would read as a GATEWAY bug.
    if env["type"] == "busy":
        reason = "backend_busy"
    elif isinstance(exc, Unavailable):
        reason = "backend_unavailable"
    else:
        reason = "backend_rejected"
    return tag(exc, reason)
