import asyncio
from typing import ClassVar

import pytest
from fastmcp import Client, FastMCP

from beherouter.backends.backing import McpBacking
from beherouter.backends.mcp import (
    MCPClientExecutor,
    backend_from_client,
    build_transport,
)
from beherouter.errors import Unavailable, UsageError


@pytest.fixture
def fake_server():
    s = FastMCP("fakegitea")

    @s.tool
    def list_issues(repo: str) -> str:
        """List issues in a repo"""
        return f"issues for {repo}"

    @s.tool
    def create_repo(name: str) -> str:
        """Create a new repository"""
        return f"created {name}"

    return s


async def test_backend_from_client_lists_tools(fake_server):
    async with Client(fake_server) as c:
        b = await backend_from_client("fakegitea", c, pinned=["list_issues"])
    assert {d.name for d in b.descriptors} == {"list_issues", "create_repo"}
    assert [d.name for d in b.pinned] == ["list_issues"]
    assert b.kind == "mcp"


async def test_backend_descriptors_carry_schema_and_summary(fake_server):
    async with Client(fake_server) as c:
        b = await backend_from_client("fakegitea", c)
    d = {x.name: x for x in b.descriptors}["list_issues"]
    assert "issues" in d.summary.lower()
    assert d.schema["properties"]["repo"]["type"] == "string"


async def test_no_pinned_means_nothing_pinned(fake_server):
    """mcp backends have no manifest 'pinned' flag — the registry decides."""
    async with Client(fake_server) as c:
        b = await backend_from_client("fakegitea", c)
    assert b.pinned == []


async def test_mcp_executor_forwards(fake_server):
    async with Client(fake_server) as c:
        ex = MCPClientExecutor(c)
        out = await ex.run("list_issues", {"repo": "acme/x"})
    assert "acme/x" in str(out)


async def test_unknown_tool_is_a_usage_error(fake_server):
    """An unknown tool name is a caller mistake, not a backend outage.

    This test previously asserted Unavailable. That conflated a bad argument
    with a dead subprocess, and Unavailable is a CONVENTIONS-level
    classification with a reserved exit code -- so a backend UsageError
    arriving as Unavailable reads to every monitor as an outage.
    """
    async with Client(fake_server) as c:
        ex = MCPClientExecutor(c)
        with pytest.raises(UsageError):
            await ex.run("no_such_tool", {})


async def test_backend_tool_error_is_a_usage_error():
    """isError:true is a successful MCP response the model should self-correct
    against -- the doc's Error Handling case."""
    s = FastMCP("boomer")

    @s.tool
    def boom(x: str) -> str:
        """Always fails"""
        raise ValueError("action 'create' does not take: archive")

    async with Client(s) as c:
        ex = MCPClientExecutor(c)
        with pytest.raises(UsageError) as caught:
            await ex.run("boom", {"x": "1"})
    assert "does not take: archive" in str(caught.value)


async def test_transport_failure_is_unavailable():
    """A dead backend is still an outage. The split must not swallow that."""
    from beherouter.backends.backing import McpBacking
    from beherouter.backends.mcp import ReconnectingMCPExecutor, build_transport

    transport = build_transport(
        McpBacking(name="dead", transport="http", url="http://127.0.0.1:1/mcp")
    )
    ex = ReconnectingMCPExecutor(transport)
    with pytest.raises(Unavailable):
        await ex.run("anything", {})


def test_build_transport_stdio():
    t = build_transport(
        McpBacking(name="g", transport="stdio", cmd="gitea-mcp --x")
    )
    assert t is not None


def test_build_transport_http():
    t = build_transport(
        McpBacking(name="p", transport="http", url="http://x/mcp")
    )
    assert t is not None


def test_build_transport_rejects_bad_backing():
    with pytest.raises(UsageError):
        build_transport(McpBacking(name="x", transport="smoke-signal"))


# --- stdio credential passthrough -------------------------------------------
#
# The MCP SDK scrubs a stdio subprocess's environment down to a 6-var safe list
# (HOME/LOGNAME/PATH/SHELL/TERM/USER), so a backend's credentials reach it ONLY
# if the transport is given an explicit `env`. Without these, a Gitea surface
# lists and searches perfectly while every actual tool call fails with
# "token is required" — the failure mode is invisible to a tool-list smoke test.


def test_stdio_transport_carries_backing_env():
    t = build_transport(
        McpBacking(
            name="g",
            transport="stdio",
            cmd="gitea-mcp --transport stdio",
            env={"GITEA_HOST": "http://gitea.example", "GITEA_ACCESS_TOKEN": "t0ken"},
        )
    )
    assert t.env["GITEA_ACCESS_TOKEN"] == "t0ken"
    assert t.env["GITEA_HOST"] == "http://gitea.example"


def test_stdio_transport_keeps_the_default_safe_env():
    """Entry env must ADD to the SDK's safe list, not replace it — dropping PATH
    would leave the subprocess unable to find its own helper binaries."""
    t = build_transport(
        McpBacking(
            name="g", transport="stdio", cmd="x", env={"TOKEN": "v"}
        )
    )
    assert "PATH" in t.env


def test_no_env_on_backing_leaves_transport_default():
    t = build_transport(McpBacking(name="g", transport="stdio", cmd="x"))
    assert t.env is None


def test_http_transport_carries_backing_env_as_headers():
    """http backends carry their credentials as request headers.

    The backing arrives ALREADY RESOLVED — `${VAR}` expansion moved up into the
    load path so every backing shares one rule (tests/test_envexpand.py).
    """
    t = build_transport(
        McpBacking(
            name="p",
            transport="http",
            url="http://x/mcp",
            env={"X-API-Key": "pk-1"},
        )
    )
    assert t.headers["X-API-Key"] == "pk-1"


# --- payload extraction: `.data` is not always populated ----------------------


class _Res:
    """Stand-in for fastmcp's CallToolResult, whose `.data` is None whenever the
    backend tool has no output schema."""

    def __init__(self, data=None, structured_content=None, content=None):
        self.data = data
        self.structured_content = structured_content
        self.content = content or []


class _Blob:
    def __init__(self, text):
        self.text = text


class _FakeClient:
    def __init__(self, res):
        self._res = res

    async def call_tool(self, verb, args):
        return self._res


async def test_executor_falls_back_to_structured_content():
    """LIVE BUG 2026-08-04: office-mcp's `discover` returned its payload as
    structured_content with `.data` None, so the gateway forwarded
    {"result": null} and every call looked successful but empty."""
    payload = {"tools": [{"name": "pdf_merge"}]}
    ex = MCPClientExecutor(_FakeClient(_Res(data=None, structured_content=payload)))
    assert await ex.run("discover", {}) == {"result": payload}


async def test_executor_falls_back_to_text_content():
    ex = MCPClientExecutor(
        _FakeClient(_Res(data=None, structured_content=None, content=[_Blob("hello")]))
    )
    assert await ex.run("t", {}) == {"result": "hello"}


async def test_executor_prefers_data_when_present():
    ex = MCPClientExecutor(
        _FakeClient(_Res(data={"a": 1}, structured_content={"b": 2}))
    )
    assert await ex.run("t", {}) == {"result": {"a": 1}}


async def test_executor_empty_result_stays_none():
    ex = MCPClientExecutor(_FakeClient(_Res()))
    assert await ex.run("t", {}) == {"result": None}


# --- extra text blocks beside a structured result ----------------------------


async def test_a_structured_result_keeps_an_extra_text_block():
    """REQUEST 2026-10-08: a Plane middleware appends "NOT ASSIGNED: …" to a
    structured `workitem` result; `_payload` picked `.data` and the note never
    reached the model, which reported the assignment as done."""
    item = {"id": "wi-1", "assignees": ["a"]}
    res = _Res(
        data=item,
        structured_content=item,
        content=[_Blob('{"id":"wi-1","assignees":["a"]}'), _Blob("NOT ASSIGNED: b")],
    )
    ex = MCPClientExecutor(_FakeClient(res))
    assert await ex.run("t", {}) == {"result": item, "notes": ["NOT ASSIGNED: b"]}


async def test_a_structured_result_alone_has_no_notes():
    item = {"id": "wi-1"}
    res = _Res(data=item, structured_content=item, content=[_Blob('{\n  "id": "wi-1"\n}')])
    assert await MCPClientExecutor(_FakeClient(res)).run("t", {}) == {"result": item}


@pytest.mark.parametrize("value, text", [("hello", "hello"), (3, "3"), ([1, 2], "[1,2]")])
async def test_fastmcps_wrapped_primitive_is_not_a_note(value, text):
    res = _Res(data=value, structured_content={"result": value}, content=[_Blob(text)])
    assert await MCPClientExecutor(_FakeClient(res)).run("t", {}) == {"result": value}


async def test_a_text_only_result_is_unchanged():
    res = _Res(content=[_Blob("one"), _Blob("two")])
    assert await MCPClientExecutor(_FakeClient(res)).run("t", {}) == {"result": "one\ntwo"}


async def test_notes_survive_a_real_fastmcp_round_trip():
    """The request's reproduction, through a real Client session and the
    reconnecting executor every attached http/stdio surface uses."""
    from fastmcp.client.transports import FastMCPTransport
    from fastmcp.server.middleware import Middleware
    from mcp.types import TextContent
    from pydantic import BaseModel

    from beherouter.backends.mcp import ReconnectingMCPExecutor

    class WorkItem(BaseModel):
        id: str
        assignees: list[str]

    srv = FastMCP("plane-like")

    @srv.tool
    def create_work_item(name: str) -> WorkItem:
        return WorkItem(id="wi-1", assignees=["a"])

    class AddNote(Middleware):
        async def on_call_tool(self, context, call_next):
            r = await call_next(context)
            r.content = [*r.content, TextContent(type="text", text="NOT ASSIGNED: b")]
            return r

    srv.add_middleware(AddNote())
    out = await ReconnectingMCPExecutor(FastMCPTransport(srv)).run(
        "create_work_item", {"name": "x"}
    )
    assert out["notes"] == ["NOT ASSIGNED: b"]
    assert out["result"].id == "wi-1"


@pytest.fixture
def annotated_server():
    """A backend that annotates some tools and not others.

    The unannotated tool is the important one: it is the shape that made every
    Plane delete advertise as read-only.
    """
    s = FastMCP("annotated")

    @s.tool(annotations={"readOnlyHint": True})
    def list_things() -> str:
        """List things"""
        return "things"

    @s.tool(annotations={"readOnlyHint": False, "destructiveHint": True})
    def delete_thing(id: str) -> str:
        """Delete a thing"""
        return f"deleted {id}"

    @s.tool
    def unannotated(x: str) -> str:
        """No annotations at all"""
        return x

    return s


async def test_read_only_annotation_becomes_mutating_false(annotated_server):
    async with Client(annotated_server) as c:
        b = await backend_from_client("annotated", c)
    d = {x.name: x for x in b.descriptors}
    assert d["list_things"].mutating is False


async def test_destructive_annotation_becomes_mutating_true(annotated_server):
    """The gap this closes: every Plane delete advertised as non-mutating."""
    async with Client(annotated_server) as c:
        b = await backend_from_client("annotated", c)
    d = {x.name: x for x in b.descriptors}
    assert d["delete_thing"].mutating is True


async def test_unannotated_tool_is_mutating_none(annotated_server):
    """Unknown, not False. Absence of evidence is not evidence of safety."""
    async with Client(annotated_server) as c:
        b = await backend_from_client("annotated", c)
    d = {x.name: x for x in b.descriptors}
    assert d["unannotated"].mutating is None
    assert d["unannotated"].annotations is None


async def test_annotations_are_stored_as_plain_dicts(annotated_server):
    """Descriptors must not hold SDK pydantic objects: they are serialized by
    costing.py and compared in tests."""
    async with Client(annotated_server) as c:
        b = await backend_from_client("annotated", c)
    d = {x.name: x for x in b.descriptors}
    ann = d["delete_thing"].annotations
    assert isinstance(ann, dict)
    assert ann["destructiveHint"] is True
    assert "readOnlyHint" in ann


async def test_output_schema_is_carried(annotated_server):
    """FastMCP derives an outputSchema from the return annotation."""
    async with Client(annotated_server) as c:
        b = await backend_from_client("annotated", c)
    d = {x.name: x for x in b.descriptors}
    assert d["list_things"].output_schema is not None
    assert d["list_things"].output_schema["type"] == "object"


# --- relist: only the mcp backing can re-fetch its catalogue ----------------


async def test_mcp_backend_relister_refetches_the_catalogue(fake_server):
    """The relister must see the backend's CURRENT catalogue, not a snapshot."""
    async with Client(fake_server) as c:
        b = await backend_from_client("fake", c, pinned=["list_issues"])
        assert b.relist is not None
        again = await b.relist()
    assert {d.name for d in again} == {d.name for d in b.descriptors}


async def test_mcp_relister_preserves_the_pin_list(fake_server):
    async with Client(fake_server) as c:
        b = await backend_from_client("fake", c, pinned=["list_issues"])
        again = await b.relist()
    assert [d.name for d in again if d.pinned] == ["list_issues"]


async def test_a_tool_annotated_without_read_only_hint_is_mutating():
    """The security-relevant branch of `_mutating`'s `.get(..., False)` default.

    A backend may annotate SOMETHING without annotating `readOnlyHint` — the dict
    is non-empty, so the tri-state's `None` arm does not apply, and MCP's own
    spec default for a missing `readOnlyHint` is False. That makes the tool
    mutating, which is the safe reading: an unstated read-only claim is not a
    read-only claim.
    """
    s = FastMCP("partly-annotated")

    @s.tool(annotations={"openWorldHint": True})
    def reaches_the_internet(q: str) -> str:
        """Queries something out there"""
        return q

    async with Client(s) as c:
        b = await backend_from_client("partly", c)
    d = {x.name: x for x in b.descriptors}["reaches_the_internet"]
    assert d.annotations == {"openWorldHint": True}  # non-empty, no readOnlyHint
    assert d.mutating is True


async def test_stdio_refuses_per_request_headers():
    """The silent discard this replaces attached green and forwarded nothing."""
    backing = McpBacking(name="demo", transport="stdio", cmd="/bin/true")
    with pytest.raises(UsageError, match="stdio"):
        build_transport(backing, {"authorization": "Bearer t"})


def test_http_identity_headers_override_the_attach_time_env():
    backing = McpBacking(
        name="demo",
        transport="http",
        url="https://backend.test/mcp",
        env={"x-api-key": "deployment", "x-tenant": "acme"},
    )
    transport = build_transport(backing, {"x-api-key": "per-user"})
    assert transport.headers["x-api-key"] == "per-user"
    assert transport.headers["x-tenant"] == "acme"


async def test_reconnecting_executor_builds_a_per_identity_transport(monkeypatch):
    from beherouter.backends import mcp as mcp_backend
    from beherouter.identity import CallIdentity

    seen = []

    class FakeClient:
        def __init__(self, transport):
            seen.append(transport)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def call_tool(self, verb, args):
            class R:
                data: ClassVar[dict] = {"ok": True}

            return R()

    monkeypatch.setattr(mcp_backend, "Client", FakeClient)
    backing = McpBacking(name="demo", transport="http", url="https://backend.test/mcp")
    executor = mcp_backend.ReconnectingMCPExecutor(
        mcp_backend.build_transport(backing), backing=backing
    )
    await executor.run("ping", {})
    await executor.run(
        "ping", {}, identity=CallIdentity(subject="alice", headers={"x-api-key": "pat"})
    )
    assert not seen[0].headers
    assert seen[1].headers == {"x-api-key": "pat"}


async def test_an_identity_without_a_backing_is_a_usage_error():
    from beherouter.backends.mcp import ReconnectingMCPExecutor
    from beherouter.identity import CallIdentity

    backing = McpBacking(name="demo", transport="http", url="https://backend.test/mcp")
    executor = ReconnectingMCPExecutor(build_transport(backing))
    with pytest.raises(UsageError):
        await executor.run(
            "ping", {}, identity=CallIdentity(subject="a", headers={"x": "y"})
        )


async def test_output_schema_is_dropped_when_the_backing_declines(annotated_server):
    """A backend whose replies break its own outputSchema can opt out of having
    it republished; the tool itself is still listed and callable."""
    async with Client(annotated_server) as c:
        b = await backend_from_client(
            "annotated", c, republish_output_schema=False
        )
    d = {x.name: x for x in b.descriptors}
    assert d["list_things"].output_schema is None
    assert d["list_things"].annotations is not None


async def test_relist_keeps_declining_the_output_schema(annotated_server):
    """The TTL refresh must not quietly bring the broken schema back."""
    async with Client(annotated_server) as c:
        b = await backend_from_client(
            "annotated", c, republish_output_schema=False
        )
        fresh = await b.relist()
    assert all(x.output_schema is None for x in fresh)


async def test_a_missing_stdio_binary_is_refused_by_name_with_the_override():
    """The `plane` plugin's default `cmd` assumes an image that ships
    plane-mcp-server. On one that does not, the old failure was an OSError
    wrapped in "could not attach", naming neither the file nor the way out."""
    from beherouter.backends.mcp import load_mcp_backend

    backing = McpBacking(
        name="plane", transport="stdio", cmd="/opt/nowhere/bin/plane-mcp-server stdio"
    )
    with pytest.raises(UsageError) as e:
        await load_mcp_backend(backing)
    msg = str(e.value)
    assert "/opt/nowhere/bin/plane-mcp-server" in msg
    assert "[plane.config]" in msg and "`cmd`" in msg


def test_stdio_children_inherit_the_gateways_trust_store(monkeypatch):
    """The chart's caBundle points SSL_CERT_FILE/REQUESTS_CA_BUNDLE at a merged
    bundle; a stdio child is started with a scrubbed environment and would
    otherwise fail TLS to a backend behind the same private CA."""
    monkeypatch.setenv("SSL_CERT_FILE", "/etc/beherouter/ca/ca-bundle.crt")
    monkeypatch.setenv("REQUESTS_CA_BUNDLE", "/etc/beherouter/ca/ca-bundle.crt")
    monkeypatch.setenv("SOME_SECRET", "must-not-leak")
    t = build_transport(McpBacking(name="g", transport="stdio", cmd="x"))
    assert t.env["SSL_CERT_FILE"] == "/etc/beherouter/ca/ca-bundle.crt"
    assert t.env["REQUESTS_CA_BUNDLE"] == "/etc/beherouter/ca/ca-bundle.crt"
    assert "SOME_SECRET" not in t.env


class _RaisingClient:
    def __init__(self, exc):
        self._exc = exc

    async def call_tool(self, verb, args):
        raise self._exc


def _http_error(status: int):
    import httpx

    req = httpx.Request("POST", "http://backend/mcp")
    return httpx.HTTPStatusError(
        f"{status}", request=req, response=httpx.Response(status, request=req)
    )


@pytest.mark.parametrize(
    ("status", "expected"),
    [(503, Unavailable), (500, Unavailable), (401, UsageError), (403, UsageError)],
)
async def test_a_backend_http_status_is_classified_and_carried(status, expected):
    """An MCP backend answering HTTP 4xx/5xx surfaces as a bare
    httpx.HTTPStatusError (measured, fastmcp 3.4). A 5xx is an outage, a 4xx
    the backend refusing the call; either way the status reaches the audit
    line, which used to say `status: null` for every call."""
    ex = MCPClientExecutor(_RaisingClient(_http_error(status)))
    with pytest.raises(expected) as caught:
        await ex.run("t", {})
    assert caught.value.context["status"] == status


async def test_a_wrapped_http_status_is_found_in_the_cause_chain():
    try:
        try:
            raise _http_error(502)
        except Exception as inner:
            raise RuntimeError("transport failed") from inner
    except RuntimeError as outer:
        exc = outer
    ex = MCPClientExecutor(_RaisingClient(exc))
    with pytest.raises(Unavailable) as caught:
        await ex.run("t", {})
    assert caught.value.context["status"] == 502


async def test_a_failure_with_no_http_status_carries_none():
    ex = MCPClientExecutor(_RaisingClient(ConnectionError("refused")))
    with pytest.raises(Unavailable) as caught:
        await ex.run("t", {})
    assert "status" not in caught.value.context


async def test_a_tool_error_carries_no_status():
    """isError:true has no HTTP status, and its text is never sniffed for one:
    it stays backend_rejected, with no status."""
    from fastmcp.exceptions import ToolError

    ex = MCPClientExecutor(_RaisingClient(ToolError("upstream said 500")))
    with pytest.raises(UsageError) as caught:
        await ex.run("t", {})
    assert "status" not in caught.value.context


async def test_closing_a_stdio_backend_stops_its_warm_subprocess():
    """`keep_alive=True` keeps a stdio child running between calls; nothing
    stopped it when the gateway dropped the backend, so every reload that
    changed or removed a stdio surface left its old subprocess running."""
    import sys
    from pathlib import Path

    from beherouter.backends.mcp import load_mcp_backend
    from beherouter.gateway import close_backend

    server = Path(__file__).parent / "fixtures" / "generic_mcp.py"
    backend = await load_mcp_backend(
        McpBacking(name="g", transport="stdio", cmd=f"{sys.executable} {server} stdio")
    )
    transport = backend.executor._transport
    await backend.executor.run(backend.descriptors[0].name, {})
    assert transport._connect_task is not None  # warm: the child is running
    await close_backend(backend)
    assert transport._connect_task is None


@pytest.mark.parametrize("exc", [RuntimeError("list failed"), asyncio.CancelledError()])
async def test_a_failed_stdio_attach_stops_the_child_it_spawned(monkeypatch, exc):
    """A child spawned for the attach's own session, then dropped because the
    listing failed or the attach was cancelled (a reload removing a retrying
    surface), must not stay alive behind `keep_alive`."""
    import sys
    from pathlib import Path

    from beherouter.backends import mcp as mcp_backend

    seen = {}
    real_build = mcp_backend.build_transport

    def build(backing, headers=None):
        seen["t"] = real_build(backing, headers)
        return seen["t"]

    async def failing_list(*a, **kw):
        assert seen["t"]._connect_task is not None  # the child is up
        raise exc

    monkeypatch.setattr(mcp_backend, "build_transport", build)
    monkeypatch.setattr(mcp_backend, "backend_from_client", failing_list)
    server = Path(__file__).parent / "fixtures" / "generic_mcp.py"
    with pytest.raises((Unavailable, asyncio.CancelledError)):
        await mcp_backend.load_mcp_backend(
            McpBacking(name="g", transport="stdio", cmd=f"{sys.executable} {server} stdio")
        )
    assert seen["t"]._connect_task is None


async def test_a_loaded_stdio_backend_relists_over_a_fresh_session():
    import sys
    from pathlib import Path

    from beherouter.backends.mcp import load_mcp_backend
    from beherouter.gateway import close_backend

    server = Path(__file__).parent / "fixtures" / "generic_mcp.py"
    backend = await load_mcp_backend(
        McpBacking(name="g", transport="stdio", cmd=f"{sys.executable} {server} stdio")
    )
    try:
        again = await backend.relist()
    finally:
        await close_backend(backend)
    assert {d.name for d in again} == {d.name for d in backend.descriptors}


@pytest.mark.parametrize(
    ("backing", "missing"),
    [
        (McpBacking(name="s", transport="stdio"), "'cmd'"),
        (McpBacking(name="h", transport="http"), "'url'"),
    ],
)
def test_build_transport_requires_its_endpoint(backing, missing):
    with pytest.raises(UsageError, match=missing):
        build_transport(backing)


async def test_a_json_text_block_that_differs_from_the_result_is_a_note():
    item = {"id": "wi-1"}
    res = _Res(data=item, structured_content=item, content=[_Blob('{"warning": "partial"}')])
    assert await MCPClientExecutor(_FakeClient(res)).run("t", {}) == {
        "result": item,
        "notes": ['{"warning": "partial"}'],
    }


def test_http_status_stops_on_a_cyclic_cause_chain():
    from beherouter.backends.mcp import http_status

    e = RuntimeError("loops")
    e.__cause__ = e
    assert http_status(e) is None


async def test_a_reconnecting_executors_tool_error_is_a_usage_error(monkeypatch):
    from fastmcp.exceptions import ToolError

    from beherouter.backends import mcp as mcp_backend

    class FakeClient:
        def __init__(self, transport):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def call_tool(self, verb, args):
            raise ToolError("no such project")

    monkeypatch.setattr(mcp_backend, "Client", FakeClient)
    backing = McpBacking(name="demo", transport="http", url="https://backend.test/mcp")
    executor = mcp_backend.ReconnectingMCPExecutor(build_transport(backing))
    with pytest.raises(UsageError, match="backend rejected 'ping': no such project"):
        await executor.run("ping", {})


_BUSY_TEXT = (
    '{"error": {"type": "busy", "title": "the server is busy", "code": 6, '
    '"context": {"limit": "max_concurrent_runs", "in_flight": 1, "retry_after_s": 5}}}'
)


async def test_a_tool_error_envelope_keeps_its_type_and_context():
    from fastmcp.exceptions import ToolError

    ex = MCPClientExecutor(_RaisingClient(ToolError(_BUSY_TEXT)))
    with pytest.raises(Unavailable) as caught:
        await ex.run("behesid_run", {})
    assert caught.value.envelope()["error"]["type"] == "busy"
    assert caught.value.context["retry_after_s"] == 5
    assert caught.value.context["reason"] == "backend_busy"


async def test_a_tool_error_envelope_with_a_domain_code_stays_rejected():
    from fastmcp.exceptions import ToolError

    text = '{"error": {"type": "findings", "title": "t", "code": 10}}'
    ex = MCPClientExecutor(_RaisingClient(ToolError(text)))
    with pytest.raises(UsageError, match="backend rejected 't'"):
        await ex.run("t", {})


async def test_a_reconnecting_executor_keeps_a_busy_envelope(monkeypatch):
    from fastmcp.exceptions import ToolError

    from beherouter.backends import mcp as mcp_backend

    class FakeClient:
        def __init__(self, transport):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def call_tool(self, verb, args):
            raise ToolError(_BUSY_TEXT)

    monkeypatch.setattr(mcp_backend, "Client", FakeClient)
    backing = McpBacking(name="demo", transport="http", url="https://backend.test/mcp")
    executor = mcp_backend.ReconnectingMCPExecutor(build_transport(backing))
    with pytest.raises(Unavailable) as caught:
        await executor.run("ping", {})
    assert caught.value.envelope()["error"]["type"] == "busy"
