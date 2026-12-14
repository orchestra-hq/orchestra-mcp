"""Output schemas for generated tools: precise enough to type a result, lenient enough
never to refuse one.

Code Mode clients build each tool's return type from its ``outputSchema``, and render
it into the prompt, so a schema is tokens the model re-reads. MCP clients also validate
every result against it, so a constraint the API's response drifts from (an added
field, a new enum value) would fail the call rather than just mistype it. What is kept
is the shape: types, properties, required keys and items, down to a fixed depth.
"""

_KEPT_KEYS = ("type", "required")
_UNIONS = ("anyOf", "oneOf", "allOf")


def typed_output_schema(schema: dict | None) -> dict | None:
    """The schema a generated tool advertises for its result, from the full one FastMCP
    extracts from the route's success response.

    It types the response's own fields, and the fields of the items in its top-level
    lists (a page's results); deeper objects stay `dict[str, Any]`.

    A response that is not an object is left without one. FastMCP wraps it as
    ``{"result": ...}`` to satisfy MCP, which requires an object schema, but clients
    unwrap it again, so the wrapper would describe a value the caller never sees.
    """
    if not schema or schema.get("x-fastmcp-wrap-result"):
        return None
    return _trim(schema, schema.get("$defs", {}), typed=True, typed_items=False, response=True)


def _trim(schema, defs: dict, typed: bool, typed_items: bool, response: bool = False) -> dict:
    """Keep the shape of ``schema``: its properties when ``typed``, and its items'
    properties when ``typed_items``. Only the ``response`` itself passes ``typed_items``
    on to its fields."""
    if not isinstance(schema, dict):
        return {}
    ref = schema.get("$ref")
    if isinstance(ref, str) and ref.startswith("#/$defs/"):
        return _trim(defs.get(ref.removeprefix("#/$defs/")), defs, typed, typed_items, response)

    trimmed = {key: schema[key] for key in _KEPT_KEYS if key in schema}
    if typed and "properties" in schema:
        trimmed["properties"] = {
            name: _trim(prop, defs, typed=False, typed_items=response)
            for name, prop in schema["properties"].items()
        }
    else:
        trimmed.pop("required", None)
    if typed and isinstance(schema.get("additionalProperties"), dict):
        trimmed["additionalProperties"] = _trim(
            schema["additionalProperties"], defs, typed=False, typed_items=False
        )
    if "items" in schema:
        trimmed["items"] = _trim(schema["items"], defs, typed=typed_items, typed_items=False)
    for key in _UNIONS:
        if key in schema:
            # oneOf becomes anyOf: branches trimmed to the same shape would all match.
            trimmed["allOf" if key == "allOf" else "anyOf"] = [
                _trim(branch, defs, typed, typed_items, response) for branch in schema[key]
            ]
    return trimmed
