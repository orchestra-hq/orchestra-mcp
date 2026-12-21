"""Output schemas for generated tools: the response's top-level fields and their types.

Code Mode clients build each tool's return type from its ``outputSchema``. With none
more specific than "an object", the model can't tell a page from a list and writes
fallback code that iterates the result's keys, which its type check then refuses.
Naming the top-level fields, and which are always present, is enough to prevent that.

Anything deeper is left as `Any`-typed objects and lists, for two reasons. Code Mode
renders these types into the prompt, so a deeper schema is tokens the model re-reads.
And MCP servers and clients validate every result against the schema, so a constraint
the API's response outgrows (an added field, a new enum value) would fail the call.
"""

_UNIONS = ("anyOf", "oneOf")


def typed_output_schema(schema: dict | None) -> dict | None:
    """The schema a generated tool advertises for its result, from the full one FastMCP
    extracts from the route's success response.

    A response that is not an object is left without one. FastMCP wraps it as
    ``{"result": ...}`` to satisfy MCP, which requires an object schema, but clients
    unwrap it again, so the wrapper would describe a value the caller never sees.
    """
    if not schema or schema.get("x-fastmcp-wrap-result"):
        return None
    defs = schema.get("$defs", {})
    properties, required = {}, []
    # A composed response's fields are those of all its parts.
    for part in [schema, *(_resolve(branch, defs) for branch in schema.get("allOf", []))]:
        part_properties = part.get("properties", {})
        for name, prop in part_properties.items():
            properties[name] = _shape(prop, defs)
        # The API leaves null fields out of its responses, so one that may be null may be absent.
        required += [
            name
            for name in part.get("required", [])
            if name not in required and not _nullable(part_properties.get(name), defs)
        ]
    typed = {"type": "object", "properties": properties}
    if required:
        typed["required"] = required
    return typed


def _resolve(schema, defs: dict) -> dict:
    if not isinstance(schema, dict):
        return {}
    ref = schema.get("$ref")
    if isinstance(ref, str) and ref.startswith("#/$defs/"):
        return _resolve(defs.get(ref.removeprefix("#/$defs/")), defs)
    return schema


def _nullable(schema, defs: dict) -> bool:
    schema = _resolve(schema, defs)
    if schema.get("type") == "null" or (
        isinstance(schema.get("type"), list) and "null" in schema["type"]
    ):
        return True
    return any(_nullable(branch, defs) for key in _UNIONS for branch in schema.get(key, []))


def _shape(schema, defs: dict) -> dict:
    """A field's type: scalar, object or list, and which of those when it may be several,
    without an object's own fields."""
    schema = _resolve(schema, defs)
    shape = {"type": schema["type"]} if "type" in schema else {}
    if "items" in schema:
        shape["items"] = _shape(schema["items"], defs)
    # oneOf becomes anyOf: branches reduced to the same shape would all match.
    branches = [branch for key in _UNIONS for branch in schema.get(key, [])]
    if branches:
        shape["anyOf"] = [_shape(branch, defs) for branch in branches]
    if "allOf" in schema:
        shape["allOf"] = [_shape(branch, defs) for branch in schema["allOf"]]
    return shape
