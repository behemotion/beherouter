import pytest

from beherouter.errors import Unavailable
from beherouter.manifest import load_schema, validate_manifest

VALID = {
    "tool": "demo",
    "version": "0.1.0",
    "summary": "x",
    "verbs": [
        {"name": "search", "summary": "s", "args": [], "pinned": True, "mutating": False}
    ],
}


def test_schema_loads():
    schema = load_schema()
    assert schema["required"] == ["tool", "version", "summary", "verbs"]


def test_valid_manifest_passes():
    validate_manifest(VALID)  # no raise


def test_invalid_manifest_raises_unavailable():
    bad = {"tool": "demo"}  # missing required keys
    with pytest.raises(Unavailable):
        validate_manifest(bad)


def test_extra_key_is_rejected():
    """The contract is closed (additionalProperties: false at every level).

    A sibling emitting an extra key fails attach with exit 6 — intentional, per
    HARNESS-DIVERGENCES #4. Pinned here so nobody 'helpfully' loosens the schema.
    """
    extra = {**VALID, "extra_key": "nope"}
    with pytest.raises(Unavailable):
        validate_manifest(extra)


def test_a_beheaxi_0_3_manifest_passes():
    """Every field 0.3.x added. A tool gains `description` and `default` just by
    upgrading, so a gateway that refused them would refuse the whole suite."""
    manifest = {
        **VALID,
        "health": "doctor",
        "verbs": [
            {
                "name": "doctor",
                "summary": "s",
                "args": [
                    {"name": "--deep", "type": "boolean", "required": False,
                     "description": "Check the store too.", "default": False},
                    {"name": "--param", "type": "object", "required": False},
                ],
                "pinned": True,
                "mutating": False,
                "long": True,
                "exit_codes": [{"code": 10, "meaning": "unhealthy"}],
                "input_json": True,
                "input_schema": {"type": "object"},
                "output_schema": {"type": "object"},
            }
        ],
    }
    validate_manifest(manifest)  # no raise


def test_bad_arg_type_is_rejected():
    bad = {
        **VALID,
        "verbs": [
            {
                "name": "search",
                "summary": "s",
                "args": [{"name": "q", "type": "datetime", "required": True}],
                "pinned": True,
                "mutating": False,
            }
        ],
    }
    with pytest.raises(Unavailable):
        validate_manifest(bad)


def test_schema_falls_back_to_the_source_tree_when_not_a_packaged_resource(monkeypatch):
    import beherouter.manifest as manifest

    def no_resource(_pkg):
        raise ModuleNotFoundError("beheaxi")

    packaged = load_schema()
    load_schema.cache_clear()
    monkeypatch.setattr(manifest, "files", no_resource)
    try:
        assert load_schema() == packaged
    finally:
        load_schema.cache_clear()
