NAMESPACES_INTERNAL = ["Internal", "Profile", "Template"]

schema_attribute_type_mapping = {
    "Text": "String",
    "Number": "Integer",
    "Boolean": "Boolean",
    "DateTime": "DateTime",
    "Enum": "String",
}

_ALLOWED_PLACEHOLDERS = {"date", "hex", "user"}

AUTH_MODE_NONE = "none"
AUTH_MODE_OIDC = "oidc"
AUTH_MODE_TOKEN_PASSTHROUGH = "token-passthrough"  # noqa: S105
AUTH_MODE_BASIC_PASSTHROUGH = "basic-passthrough"
PASSTHROUGH_AUTH_MODES = frozenset({AUTH_MODE_TOKEN_PASSTHROUGH, AUTH_MODE_BASIC_PASSTHROUGH})
