"""cli backend: derive a surface from `<cmd> describe --json` and run its verbs."""

import asyncio
import contextlib
import json
import os
import shlex
import subprocess

from ..errors import (
    AuthError,
    AxiError,
    Conflict,
    ExitCode,
    NotFound,
    Unavailable,
    UsageError,
)
from ..manifest import validate_manifest
from ..models import Backend, ToolDescriptor
from ..naming import detect_collisions, flatten
from .backing import CliBacking
from .envelope import error_from_envelope, parse_envelope


def _describe(cmd: str) -> dict:
    """Run `<cmd> describe --json` and parse the manifest."""
    try:
        proc = subprocess.run(
            [*shlex.split(cmd), "describe", "--json"],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,  # non-zero is reported as Unavailable below, not raised
        )
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError) as e:
        raise Unavailable(f"could not run '{cmd} describe --json': {e}") from e
    if proc.returncode != 0:
        raise Unavailable(
            f"'{cmd} describe --json' exited {proc.returncode}: {proc.stderr.strip()}"
        )
    try:
        return json.loads(proc.stdout)
    except json.JSONDecodeError as e:
        raise Unavailable(f"'{cmd} describe --json' did not emit JSON: {e}") from e


def build_argv(cmd: str, verb: str, schema: dict, args: dict) -> list[str]:
    """Render a manifest verb plus an args dict into an argument vector.

    beheaxi convention (describe.py:_arg_entry): REQUIRED args are positional
    (bare name), OPTIONAL args render as `--flag-name`. The manifest's
    `required` field is the source of truth here, NOT whether the wire name
    happens to carry leading dashes — a manifest that spells an optional arg
    without them still produces a flag.

    Positional order follows the manifest, which `load_cli_backend` preserves
    by building `schema` from `v["args"]` in order.

    A list repeats its flag (`--tag a --tag b`) and a map repeats it as
    `KEY=VALUE` (`--param rate=1.5`): the forms beheaxi 0.3.1 gives the `array`
    and `object` arg types. A verb that takes `--input-json` never gets here
    (`CLIExecutor.run`).
    """
    known = {}
    for wire, spec in schema.items():
        known[wire] = spec
        known[wire.lstrip("-")] = spec

    unknown = [k for k in args if k not in known]
    if unknown:
        raise UsageError(f"'{verb}': unknown argument(s) {', '.join(sorted(unknown))}")

    positionals: list[str] = []
    flags: list[str] = []
    for wire, spec in schema.items():
        bare = wire.lstrip("-")
        if wire in args:
            value = args[wire]
        elif bare in args:
            value = args[bare]
        else:
            value = None
        if value is None:
            if spec.get("required"):
                raise UsageError(f"'{verb}': missing required argument '{bare}'")
            continue
        flag = wire if wire.startswith("-") else f"--{bare}"
        if spec.get("required"):
            positionals.extend(_values(value))
        elif isinstance(value, bool):
            # A boolean flag is presence/absence, never `--flag False`.
            if value:
                flags.append(flag)
        else:
            for item in _values(value):
                flags.extend([flag, item])
    return [*shlex.split(cmd), verb, *positionals, *flags]


def _values(value) -> list[str]:
    """One argv word per item: a scalar is one, a list one per element, a map
    one `KEY=VALUE` per entry."""
    if isinstance(value, dict):
        return [f"{k}={v}" for k, v in value.items()]
    if isinstance(value, (list, tuple)):
        return [str(v) for v in value]
    return [str(value)]


# beheaxi reserves exit codes 0-9 (CONVENTIONS.md); >=10 is the tool's own.
_RESERVED: dict[int, type[AxiError]] = {
    ExitCode.INTERNAL: AxiError,
    ExitCode.USAGE: UsageError,
    ExitCode.NOT_FOUND: NotFound,
    ExitCode.AUTH: AuthError,
    ExitCode.CONFLICT: Conflict,
    ExitCode.UNAVAILABLE: Unavailable,
}

DOMAIN_EXIT_FLOOR = 10
# How long a killed verb subprocess is given to be reaped. Bounded, so a call
# that is already being abandoned never hangs on a process that will not die.
_REAP_S = 5.0


async def _kill(proc: asyncio.subprocess.Process) -> None:
    with contextlib.suppress(ProcessLookupError):
        proc.kill()
    with contextlib.suppress(TimeoutError):
        await asyncio.wait_for(proc.wait(), timeout=_REAP_S)


def _exit_error(tool: str, verb: str, code: int, stderr: str) -> Exception:
    """Map a RESERVED exit code onto the matching error class.

    Only reached for codes < DOMAIN_EXIT_FLOOR; `run()` returns domain codes as
    data instead, because a domain failure is a result the agent should read,
    not a transport fault that should abort the call.

    A beheaxi CLI writes its error envelope to stderr under `--json`; when it
    did, its type and allow-listed context travel on (`envelope.py`) — that is
    how a `busy` refusal's `retry_after_s` reaches the agent. The class still
    follows the exit code.
    """
    cls = _RESERVED.get(code, Unavailable)
    prefix = f"'{tool}': verb '{verb}' exited {code}"
    env = parse_envelope(stderr)
    if env is not None:
        return error_from_envelope(cls, prefix, env)
    return cls(f"{prefix}: {stderr}")


class CLIExecutor:
    """Run a beheaxi CLI verb as a subprocess and return its JSON object.

    `asyncio.create_subprocess_exec` rather than `subprocess.run`: `run()` is on
    the request path and this process serves every surface, so a blocking call
    stalls all of them, not just this backend. (`_describe` above may stay
    blocking — it runs once, at attach.)

    The command is an argument VECTOR, never a shell string: `args` is
    agent-supplied and must not reach a shell.
    """

    def __init__(
        self,
        tool: str,
        cmd: str,
        schemas: dict[str, dict],
        timeout: float = 60.0,
        json_input: frozenset[str] = frozenset(),
    ) -> None:
        self.tool, self.cmd, self.schemas, self.timeout = tool, cmd, schemas, timeout
        # Verbs that take their whole input as one JSON object (`input_json`).
        self.json_input = json_input

    async def run(self, verb: str, args: dict, *, identity=None) -> dict:
        schema = self.schemas.get(verb)
        if schema is None:
            raise UsageError(f"'{self.tool}': unknown verb '{verb}'")
        stdin: bytes | None = None
        if verb in self.json_input:
            # The whole input as one JSON object, which the CLI validates
            # against the schema it published. On stdin, not argv: no length
            # limit, and nothing of the call in the process list. Flags could
            # not carry all of it anyway: a nested model has none, and neither
            # does `false` for a boolean whose default is true.
            argv = [*shlex.split(self.cmd), verb, "--input-json", "-"]
            stdin = json.dumps(args or {}).encode()
        else:
            argv = build_argv(self.cmd, verb, schema, args or {})
        # Ask for machine output. A beheaxi CLI prints a HUMAN dashboard by
        # default and JSON only under `--json` (CONVENTIONS.md, beheaxi CLI
        # profile), so without this every real cli call parses a Python-repr
        # dashboard and dies as Unavailable. Not folded into build_argv: that
        # renders the AGENT's arguments, while output format is the gateway's
        # own concern. Conditional so a manifest that declares its own --json
        # arg does not get it twice.
        if "--json" not in argv:
            argv.append("--json")
        # Identity arrives as environment, MERGED ON TOP of this process's own:
        # replacing it outright would take PATH with it, and a beheaxi CLI that
        # cannot find its helper binaries fails as Unavailable for a reason
        # nothing in the message explains. None keeps the plain inheritance.
        env = (
            {**os.environ, **identity.env}
            if identity is not None and identity.env
            else None
        )
        try:
            proc = await asyncio.create_subprocess_exec(
                *argv,
                stdin=asyncio.subprocess.PIPE if stdin is not None else None,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
            )
        except (FileNotFoundError, OSError) as e:
            raise Unavailable(f"'{self.tool}': could not run {argv[0]!r}: {e}") from e
        try:
            out, err = await asyncio.wait_for(proc.communicate(stdin), timeout=self.timeout)
        except TimeoutError as e:
            raise Unavailable(
                f"'{self.tool}': verb '{verb}' exceeded {self.timeout}s"
            ) from e
        finally:
            # Also on a cancellation from OUTSIDE (the pipeline's call timeout,
            # a vanished client): cancelling communicate() does not stop the
            # process, which would otherwise run on behind the gateway.
            if proc.returncode is None:
                await _kill(proc)
        code = proc.returncode
        assert code is not None  # set once communicate() has returned
        if code >= DOMAIN_EXIT_FLOOR:
            return {
                "exit_code": code,
                "stderr": err.decode().strip(),
                "stdout": out.decode().strip(),
            }
        if code != 0:
            raise _exit_error(self.tool, verb, code, err.decode().strip())
        text = out.decode().strip()
        if not text:
            return {}
        try:
            return json.loads(text)
        except json.JSONDecodeError as e:
            raise Unavailable(
                f"'{self.tool}': verb '{verb}' did not emit JSON: {e}"
            ) from e


def load_cli_backend(backing: CliBacking) -> Backend:
    """Build a Backend from a beheaxi CLI's manifest. Raises Unavailable/Conflict."""
    manifest = _describe(backing.cmd)
    validate_manifest(manifest)
    verbs = [v["name"] for v in manifest["verbs"]]
    detect_collisions(backing.name, verbs)
    override = set(backing.pinned) if backing.pinned else None
    schemas = {v["name"]: {a["name"]: a for a in v["args"]} for v in manifest["verbs"]}
    # beheaxi 0.3.1 model verbs: `input_schema` is the JSON Schema of the whole
    # input, fields without a flag form included, so it is what the agent is
    # shown and what the call carries (`--input-json`).
    json_schemas = {
        v["name"]: v["input_schema"]
        for v in manifest["verbs"]
        if v.get("input_json") and v.get("input_schema")
    }
    descriptors = [
        ToolDescriptor(
            name=flatten(backing.name, v["name"]),
            verb=v["name"],
            summary=v["summary"],
            schema=json_schemas.get(v["name"], schemas[v["name"]]),
            pinned=(v["name"] in override) if override is not None else v["pinned"],
            mutating=v["mutating"],
        )
        for v in manifest["verbs"]
    ]
    return Backend(
        name=backing.name,
        kind="cli",
        descriptors=descriptors,
        executor=CLIExecutor(
            backing.name, backing.cmd, schemas, json_input=frozenset(json_schemas)
        ),
    )
