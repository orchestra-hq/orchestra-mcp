from jsonschema import validate

from orchestramcp.output_schema import typed_output_schema

SKILL = {
    "type": "object",
    "additionalProperties": False,
    "title": "SkillResponse",
    "properties": {
        "name": {"type": "string", "description": "The skill's name."},
        "storageProvider": {"type": "string", "enum": ["ORCHESTRA", "GITHUB"]},
        "owner": {
            "type": "object",
            "properties": {"id": {"type": "string", "format": "uuid"}},
            "required": ["id"],
        },
        "tags": {"type": "array", "items": {"type": "object", "properties": {"k": {}}}},
    },
    "required": ["name"],
}

PAGE = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "total": {"type": "integer"},
        "results": {"type": "array", "items": {"$ref": "#/$defs/SkillResponse"}},
    },
    "required": ["total", "results"],
    "$defs": {"SkillResponse": SKILL},
}


def test_a_page_types_its_fields_and_its_results_fields():
    schema = typed_output_schema(PAGE)

    assert schema["required"] == ["total", "results"]
    assert schema["properties"]["total"] == {"type": "integer"}
    item = schema["properties"]["results"]["items"]
    assert item["required"] == ["name"]
    assert item["properties"]["name"] == {"type": "string"}


def test_objects_below_the_typed_levels_stay_untyped_dicts():
    item = typed_output_schema(PAGE)["properties"]["results"]["items"]

    assert item["properties"]["owner"] == {"type": "object"}
    assert item["properties"]["tags"] == {"type": "array", "items": {"type": "object"}}


def test_a_single_object_types_its_own_fields_only():
    schema = typed_output_schema(SKILL)

    assert schema["properties"]["owner"] == {"type": "object"}
    assert schema["properties"]["tags"]["items"]["properties"] == {"k": {}}


def test_constraints_and_prose_are_dropped():
    schema = typed_output_schema(PAGE)
    text = str(schema)

    for keyword in ("additionalProperties", "enum", "format", "description", "title", "$ref"):
        assert keyword not in text, keyword
    assert "$defs" not in schema


def test_a_response_the_api_has_since_grown_still_validates():
    response = {
        "total": 1,
        "results": [{"name": "triage", "storageProvider": "GITLAB", "newField": [1, 2]}],
        "nextCursor": "abc",
    }
    validate(response, typed_output_schema(PAGE))


def test_one_of_becomes_any_of_so_branches_trimmed_alike_still_match():
    schema = typed_output_schema(
        {
            "type": "object",
            "properties": {
                "target": {
                    "oneOf": [
                        {"type": "object", "properties": {"a": {"type": "string"}}},
                        {"type": "object", "properties": {"b": {"type": "string"}}},
                    ]
                }
            },
        }
    )

    assert schema["properties"]["target"] == {"anyOf": [{"type": "object"}, {"type": "object"}]}
    validate({"target": {"a": "x"}}, schema)


def test_a_wrapped_non_object_response_advertises_no_schema():
    wrapped = {
        "type": "object",
        "properties": {"result": {"type": "array", "items": {"type": "string"}}},
        "required": ["result"],
        "x-fastmcp-wrap-result": True,
    }

    assert typed_output_schema(wrapped) is None
    assert typed_output_schema(None) is None
