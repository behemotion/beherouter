import pytest

from beherouter.args import prepare_args
from beherouter.errors import UsageError
from beherouter.models import ToolDescriptor

CLOSED = {
    "type": "object",
    "additionalProperties": False,
    "required": ["action"],
    "properties": {
        "action": {"type": "string", "enum": ["list", "create", "archive"]},
        "project_id": {"type": "string"},
        "archive": {"type": "boolean", "default": True},
    },
}
OPEN = {**CLOSED, "additionalProperties": True}
CLI = {
    "name": {"name": "name", "type": "string", "required": True},
    "--dry-run": {"name": "--dry-run", "type": "boolean", "required": False},
}


def _d(schema, name="workitem"):
    return ToolDescriptor(name=name, verb=name, summary="", schema=schema,
                          pinned=False, mutating=None)


def test_drops_none_and_default_echoes():
    """The archive=True-on-create failure, now on the run_tool path too."""
    got = prepare_args(_d(CLOSED), {"action": "create", "archive": True, "project_id": None})
    assert got == {"action": "create"}


def test_maps_param_spelling_to_wire_name():
    assert prepare_args(_d(CLI), {"name": "x", "dry_run": True}) == {
        "name": "x", "--dry-run": True,
    }


def test_accepts_wire_spelling():
    assert prepare_args(_d(CLI), {"name": "x", "--dry-run": True}) == {
        "name": "x", "--dry-run": True,
    }


def test_refuses_both_spellings_of_one_arg():
    with pytest.raises(UsageError, match="both"):
        prepare_args(_d(CLI), {"name": "x", "dry_run": True, "--dry-run": False})


def test_missing_required_lists_the_enum():
    with pytest.raises(
        UsageError, match=r"missing required arg 'action' \(one of: list, create, archive\)"
    ):
        prepare_args(_d(CLOSED), {"project_id": "p"})


def test_unknown_arg_on_closed_schema_suggests():
    with pytest.raises(UsageError, match="unknown arg 'projectId'; did you mean 'project_id'"):
        prepare_args(_d(CLOSED), {"action": "list", "projectId": "p"})


def test_unknown_arg_on_open_schema_is_forwarded():
    assert prepare_args(_d(OPEN), {"action": "list", "extra": 1}) == {
        "action": "list", "extra": 1,
    }


def test_cli_schema_is_closed():
    with pytest.raises(UsageError, match="unknown arg 'colour'"):
        prepare_args(_d(CLI), {"name": "x", "colour": "red"})


def test_empty_schema_takes_no_args():
    assert prepare_args(_d({}), {}) == {}


def test_a_union_type_degrades_to_any_instead_of_crashing():
    """`"type": ["string", "null"]` is valid JSON Schema; it used to reach a
    dict lookup as an unhashable key and raise TypeError at attach."""
    from typing import Any

    from beherouter.args import NO_DEFAULT, normalize_args

    schema = {"type": "object", "properties": {"note": {"type": ["string", "null"]}}}
    assert normalize_args(schema) == [("note", "note", Any, False, NO_DEFAULT)]


def test_param_names_are_valid_identifiers_and_never_collide():
    from beherouter.args import normalize_args

    schema = {
        "type": "object",
        "properties": {
            "2fa": {"type": "string"},
            "-": {"type": "string"},
            "class": {"type": "string"},
            "dry-run": {"type": "boolean"},
            "dry_run": {"type": "boolean"},
        },
    }
    params = [p for _w, p, *_ in normalize_args(schema)]
    assert params == ["arg_2fa", "arg_", "class_", "dry_run", "dry_run_"]
    assert all(p.isidentifier() for p in params)


# --- published_parameters: the backend's inputSchema, verbatim but for renames ---
#
# Handoff 2026-12-20 (docs/handoffs): pinned tools lost the backend's argument
# schema — unions, enums, item schemas, constraints and every description —
# because FastMCP regenerates inputSchema from the synthesized signature.


def test_published_parameters_keeps_a_union_verbatim():
    from beherouter import args as args_mod

    schema = {
        "type": "object",
        "properties": {
            "params": {
                "anyOf": [{"additionalProperties": True, "type": "object"}, {"type": "null"}],
                "default": None,
            }
        },
    }
    published = args_mod.published_parameters(schema)
    assert published["properties"]["params"] == schema["properties"]["params"]


def test_published_parameters_keeps_a_type_list():
    from beherouter import args as args_mod

    schema = {"type": "object", "properties": {"note": {"type": ["string", "null"]}}}
    published = args_mod.published_parameters(schema)
    assert published["properties"]["note"] == {"type": ["string", "null"]}


def test_published_parameters_keeps_enum_and_description():
    from beherouter import args as args_mod

    spec = {"type": "string", "enum": ["a", "b"], "description": "pick one"}
    schema = {"type": "object", "properties": {"action": spec}}
    published = args_mod.published_parameters(schema)
    assert published["properties"]["action"] == spec


def test_published_parameters_keeps_nested_item_schemas():
    from beherouter import args as args_mod

    items = {
        "type": "object",
        "properties": {
            "name": {"type": "string"},
            "assignees": {"type": "array", "items": {"type": "string"}},
        },
        "required": ["name"],
    }
    schema = {"type": "object", "properties": {"tasks": {"type": "array", "items": items}}}
    published = args_mod.published_parameters(schema)
    assert published["properties"]["tasks"]["items"] == items


def test_published_parameters_keeps_defs_and_refs():
    from beherouter import args as args_mod

    schema = {
        "type": "object",
        "properties": {"row": {"$ref": "#/$defs/row"}},
        "$defs": {"row": {"type": "object", "properties": {"name": {"type": "string"}}}},
    }
    published = args_mod.published_parameters(schema)
    assert published["$defs"] == schema["$defs"]
    assert published["properties"]["row"] == {"$ref": "#/$defs/row"}


def test_published_parameters_keeps_constraints_and_defaults():
    from beherouter import args as args_mod

    spec = {"type": "integer", "exclusiveMinimum": 0, "default": 50}
    schema = {"type": "object", "properties": {"page_size": spec}}
    published = args_mod.published_parameters(schema)
    assert published["properties"]["page_size"] == spec


def test_published_parameters_renames_wire_names_in_properties_and_required():
    from beherouter import args as args_mod

    schema = {
        "type": "object",
        "properties": {"--flag-name": {"type": "string"}, "plain": {"type": "string"}},
        "required": ["--flag-name"],
    }
    published = args_mod.published_parameters(schema)
    assert list(published["properties"]) == ["flag_name", "plain"]
    assert published["required"] == ["flag_name"]
    # the argument's own schema is untouched by the rename
    assert published["properties"]["flag_name"] == {"type": "string"}


def test_published_parameters_dedup_suffixes_match_normalize_args():
    """Two wire names can sanitize to one identifier; the published names must
    be exactly the parameter names normalize_args assigns, suffixes included."""
    from beherouter import args as args_mod

    schema = {
        "type": "object",
        "properties": {
            "dry-run": {"type": "boolean"},
            "dry_run": {"type": "boolean"},
        },
        "required": ["dry-run", "dry_run"],
    }
    expected = {wire: param for wire, param, *_ in args_mod.normalize_args(schema)}
    published = args_mod.published_parameters(schema)
    assert set(published["properties"]) == set(expected.values())
    assert sorted(published["required"]) == sorted(expected.values())


def test_published_parameters_returns_none_for_a_manifest():
    """beheaxi manifest descriptors have no JSON Schema to pass through; they
    keep today's synthesized schema."""
    from beherouter import args as args_mod

    assert args_mod.published_parameters(CLI) is None
    assert args_mod.published_parameters({}) is None


def test_published_parameters_does_not_mutate_the_backend_schema():
    from beherouter import args as args_mod

    schema = {
        "type": "object",
        "properties": {"--flag-name": {"type": "string", "enum": ["a"]}},
        "required": ["--flag-name"],
    }
    published = args_mod.published_parameters(schema)
    published["properties"]["flag_name"]["enum"].append("b")
    published["required"].append("extra")
    assert schema["properties"]["--flag-name"]["enum"] == ["a"]
    assert schema["required"] == ["--flag-name"]


def test_published_parameters_renames_without_a_required_list():
    """A schema whose args are all optional has no `required` key; the rename
    applies to `properties` alone."""
    from beherouter import args as args_mod

    schema = {"type": "object", "properties": {"--flag-name": {"type": "string"}}}
    published = args_mod.published_parameters(schema)
    assert list(published["properties"]) == ["flag_name"]
    assert "required" not in published
