# Backend error envelope passthrough (busy refusals) — design

Date: 2026-12-09. Source: `docs/handoffs/from-behesid/BEHESID-016-017-GATEWAY-CHANGES.md`.
Size: small change.

## Intent

behesid 0.1.6 refuses a long call at once when an admission limit is reached (beheaxi
`Unavailable`, exit 6, `error.type: "busy"`, `error.context: {limit, in_flight,
retry_after_s}` or `{limit, reserved_bytes}`). The gateway flattens that refusal to message
text, so an agent sees an outage (`cli`) or a bad-arguments rejection (`mcp-*`) and cannot
wait `retry_after_s` and retry. Goal: a backend's beheaxi error envelope reaches the agent as
structure: its `type` and its allow-listed `context`.

## Facts found

- beheaxi's `render_error` writes the JSON envelope to **stderr** under `--json` (the handoff
  says stdout). `backends/cli.py:_exit_error` puts stderr into the message as raw text.
- Over MCP, behesid's tool error is `isError` with `content[0].text` = the envelope JSON.
  FastMCP's client raises `ToolError(content[0].text)`; `backends/mcp.py` turns every
  `ToolError` into `UsageError` (`backend_rejected`).
- `outcomes.error_result` takes `type` from `exc.envelope()` (the class's `type_`, or an
  instance override) and filters `context` through `CONTEXT_KEYS`, which already holds
  `retry_after_s` and `limit` (the gateway's own rate limiter uses them).

## Decisions (user)

- The **agent** retries; the gateway never retries a busy refusal.
- General, not busy-only: any reserved-code envelope (cli exit 1–9; mcp envelope code in
  beheaxi's reserved set, 1–6).
- The `mcp-stdio` request log on stderr stays passed through; documented only.

## Design

1. `backends/envelope.py` (new): `parse_envelope(text) -> dict | None` returns the inner
   `error` object when `text` is a JSON object `{"error": {"type": str, "code": int, ...}}`,
   else `None`. `error_from_envelope(cls, prefix, env) -> AxiError` builds `cls` with message
   `f"{prefix}: {title}"` (`+ f" ({detail})"` when present), copies only the backend
   capacity keys `retry_after_s`, `limit`, `in_flight`, `reserved_bytes` from `context`, sets
   the instance `type_` to the envelope `type` when it differs from `cls.type_`, and always
   tags a reason: `backend_busy` when `type == "busy"`, else `backend_unavailable` for
   `Unavailable`, else `backend_rejected` (so a backend's code 1 or 5 is never `internal`).
   Text nested too deep to parse is not an envelope.
2. `cli.py`: for a reserved exit code, if stderr parses as an envelope, raise
   `error_from_envelope(_RESERVED.get(code, Unavailable), ...)`; otherwise today's behaviour.
   The class still follows the **exit code**.
3. `mcp.py` (both executors): on `ToolError`, if `str(e)` parses as an envelope whose `code`
   is in `_RESERVED`, raise `error_from_envelope(_RESERVED[code], ...)`; otherwise today's
   `UsageError("backend rejected ...")`.
4. `errors.REASONS["backend_busy"] = "refused"` *(my call: like `rate_limited`, a capacity
   refusal, so it is not counted or logged as an outage)*. `CONTEXT_KEYS` gains `in_flight`
   and `reserved_bytes`.
5. Docs: `docs/PLUGINS.md` behesid notes (busy passthrough, tokens ≥ 32 chars and a
   `beherouter` client name in `BEHESID_MCP_TOKENS_FILE`, the Host check, the stdio request
   log, `behesid_backtest`); `CHANGELOG.md` `[Unreleased]`. No version bump.

## Non-goals

Gateway-side retry; a stderr log-file setting for `mcp-stdio`; anything in behesid; changing
the class chosen for an exit code; passing unlisted backend context keys.

## Anti-goals

A backend able to spoof the gateway's classification (`reason`, `status`) or leak arbitrary
context keys to the client.

## Left to the builder

Test shapes; exact doc wording.
