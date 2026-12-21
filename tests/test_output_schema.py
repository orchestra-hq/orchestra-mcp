from jsonschema import validate

from orchestramcp.output_schema import typed_output_schema

SKILL = {
    "type": "object",
    "additionalProperties": False,
    "title": "SkillResponse",
    "properties": {
        "name": {"type": "string", "description": "The skill's name."},
        "storageProvider": {"type": "string", "enum": ["ORCHESTRA", "GITHUB"]},
    },
    "required": ["name"],
}

PAGE = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "total": {"type": "integer", "minimum": 0},
        "next": {"anyOf": [{"type": "string", "format": "uri"}, {"type": "null"}]},
        "owner": {"$ref": "#/$defs/SkillResponse"},
        "results": {"type": "array", "items": {"$ref": "#/$defs/SkillResponse"}},
    },
    "required": ["total", "results"],
    "$defs": {"SkillResponse": SKILL},
}


def test_the_response_s_fields_are_named_with_their_types():
    assert typed_output_schema(PAGE) == {
        "type": "object",
        "properties": {
            "total": {"type": "integer"},
            "next": {"anyOf": [{"type": "string"}, {"type": "null"}]},
            "owner": {"type": "object"},
            "results": {"type": "array", "items": {"type": "object"}},
        },
        "required": ["total", "results"],
    }


def test_a_response_the_api_has_since_grown_still_validates():
    response = {
        "total": 1,
        "next": None,
        "results": [{"name": "triage", "storageProvider": "GITLAB", "newField": [1, 2]}],
        "nextCursor": "abc",
    }
    validate(response, typed_output_schema(PAGE))


def test_one_of_becomes_any_of_so_branches_reduced_alike_still_match():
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


def test_a_composed_response_has_the_fields_of_all_its_parts():
    composed = {
        "allOf": [
            {"$ref": "#/$defs/SkillResponse"},
            {
                "type": "object",
                "properties": {"owner": {"allOf": [{"$ref": "#/$defs/SkillResponse"}]}},
                "required": ["owner"],
            },
        ],
        "type": "object",
        "$defs": {"SkillResponse": SKILL},
    }

    schema = typed_output_schema(composed)

    assert schema["properties"] == {
        "name": {"type": "string"},
        "storageProvider": {"type": "string"},
        "owner": {"allOf": [{"type": "object"}]},
    }
    assert schema["required"] == ["name", "owner"]
    validate({"name": "triage", "owner": {"id": "o1"}, "extra": 1}, schema)


def test_a_field_that_may_be_null_is_not_required_because_the_api_leaves_it_out():
    integration = {
        "type": "object",
        "properties": {
            "id": {"type": "string"},
            "setupDocsUrl": {"anyOf": [{"type": "string"}, {"type": "null"}]},
            "supportedAssetFeatures": {
                "anyOf": [{"type": "array", "items": {"type": "string"}}, {"type": "null"}]
            },
        },
        "required": ["id", "setupDocsUrl", "supportedAssetFeatures"],
    }

    schema = typed_output_schema(integration)

    assert schema["required"] == ["id"]
    validate({"id": "DBT_CORE"}, schema)


def test_a_wrapped_non_object_response_advertises_no_schema():
    wrapped = {
        "type": "object",
        "properties": {"result": {"type": "array", "items": {"type": "string"}}},
        "required": ["result"],
        "x-fastmcp-wrap-result": True,
    }

    assert typed_output_schema(wrapped) is None
    assert typed_output_schema(None) is None
