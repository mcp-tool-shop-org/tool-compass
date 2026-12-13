"""
Tool Compass - MCP tool annotation (ToolAnnotations) contract tests.

Every tool registered on the gateway MUST declare all four explicit boolean
behavior hints (readOnlyHint, destructiveHint, idempotentHint, openWorldHint)
so that ``tools/list`` emits a complete, behavior-accurate annotation for
100% of registered tools. These tests assert both the Python-side
``ToolAnnotations`` object returned by ``mcp.list_tools()`` and the camelCase
JSON wire shape that MCP clients actually receive over the protocol.

The expected per-tool values are the result of the behavior audit documented
in the "TOOL BEHAVIOR ANNOTATIONS" block in ``gateway.py`` — readOnlyHint is
True only for strictly pure-read handlers that touch local state with zero
index/file writes and zero subprocess/passthrough; indexing, chain-execution,
backend-passthrough and analytics-writing tools are readOnlyHint=False.
"""

from __future__ import annotations

import gateway

# The four explicit boolean hints, by their JSON (camelCase) wire alias names
# as emitted in a tools/list response.
HINT_WIRE_KEYS = (
    "readOnlyHint",
    "destructiveHint",
    "idempotentHint",
    "openWorldHint",
)

# The four hints by their Python (snake_case) attribute names on ToolAnnotations.
HINT_ATTRS = (
    "read_only_hint",
    "destructive_hint",
    "idempotent_hint",
    "open_world_hint",
)

# Audited expected values per tool, ordered
# (readOnly, destructive, idempotent, openWorld). See gateway.py for rationale.
EXPECTED_HINTS = {
    "compass": (False, False, False, True),
    "describe": (True, False, True, False),
    "execute": (False, True, False, True),
    "compass_categories": (True, False, True, False),
    "compass_servers": (True, False, True, False),
    "compass_status": (True, False, True, True),
    "compass_analytics": (True, False, True, False),
    "compass_chains": (False, True, False, True),
    "compass_sync": (False, True, True, True),
    "compass_resources": (False, False, True, True),
    "compass_prompts": (False, False, True, True),
    "read_resource": (False, False, True, True),
    "compass_audit": (True, False, True, False),
}


async def _list_tools():
    """Return the gateway's registered tools exactly as tools/list would."""
    return await gateway.mcp.list_tools()


async def test_registered_tool_set_is_known():
    """Lock the registered tool set.

    If a tool is added or removed, this fails on purpose: the new surface must
    be given an audited ToolAnnotations and listed in EXPECTED_HINTS so the
    "all four hints on 100% of tools" guarantee cannot silently regress.
    """
    tools = await _list_tools()
    names = {t.name for t in tools}
    assert names == set(EXPECTED_HINTS), (
        "Registered MCP tool set changed; audit annotations for the delta: "
        f"added={sorted(names - set(EXPECTED_HINTS))} "
        f"removed={sorted(set(EXPECTED_HINTS) - names)}"
    )


async def test_every_tool_declares_all_four_boolean_hints():
    """100% of registered tools declare all four hints as explicit booleans."""
    tools = await _list_tools()
    assert tools, "gateway registered zero tools"

    problems: list[tuple[str, str]] = []
    for t in tools:
        ann = t.annotations
        if ann is None:
            problems.append((t.name, "annotations is None"))
            continue
        for attr in HINT_ATTRS:
            value = getattr(ann, attr, None)
            if not isinstance(value, bool):
                problems.append((t.name, f"{attr}={value!r} is not an explicit bool"))

    assert not problems, f"Tools with missing/invalid boolean hints: {problems}"


async def test_tools_list_wire_emits_all_four_camelcase_hints():
    """The serialized tools/list payload carries all four camelCase hints as bools."""
    tools = await _list_tools()
    for t in tools:
        wire = t.model_dump(by_alias=True)
        ann = wire.get("annotations")
        assert ann is not None, (
            f"{t.name}: annotations absent from the tools/list wire payload"
        )
        for key in HINT_WIRE_KEYS:
            assert key in ann, f"{t.name}: {key} absent from tools/list annotations"
            assert isinstance(ann[key], bool), (
                f"{t.name}: {key}={ann[key]!r} is not an explicit boolean"
            )


async def test_hint_values_match_audited_behavior():
    """Each tool's four hints match the documented behavior audit."""
    tools = await _list_tools()
    actual = {
        t.name: (
            t.annotations.read_only_hint,
            t.annotations.destructive_hint,
            t.annotations.idempotent_hint,
            t.annotations.open_world_hint,
        )
        for t in tools
    }
    assert actual == EXPECTED_HINTS


async def test_read_only_tools_are_nondestructive_and_idempotent():
    """A read-only tool must not advertise itself as destructive, and must be idempotent.

    This is the internal-consistency rule from the MCP spec: destructiveHint /
    idempotentHint are only meaningful when readOnlyHint is False, so a
    read-only tool is non-destructive (False) and idempotent (True).
    """
    tools = await _list_tools()
    for t in tools:
        ann = t.annotations
        if ann.read_only_hint:
            assert ann.destructive_hint is False, (
                f"{t.name}: read-only yet destructive_hint=True"
            )
            assert ann.idempotent_hint is True, (
                f"{t.name}: read-only yet idempotent_hint=False"
            )
