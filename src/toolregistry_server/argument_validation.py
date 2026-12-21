"""Protocol-neutral tool argument validation.

Both the OpenAPI and MCP adapters validate a call's arguments before the
handler runs, and the rules are the same for both protocols:

* signature-derived tools go through ``Tool.validate_parameters`` so the
  arguments get the tool's coercion and unknown-key filtering;
* proxy tools (MCP / OpenAPI / LangChain, which have no ``parameters_model``)
  are checked against their JSON Schema;
* a route parameter override is authoritative for the served schema;
* a ``call_deferred`` call also validates the arguments it forwards to its
  deferred target, because core runs that target below the route.

This module raises :class:`ArgumentValidationError` with a JSON-ready
``details`` list.  Each adapter maps it to its own wire shape: a 422
``{"detail": [...]}`` for OpenAPI and an ``isError`` tool result for MCP.
"""

from __future__ import annotations

from typing import Any

from toolregistry import ValidationError

from ._vendor.jsonschema import SchemaValidationError, schema_validate
from .regex_guard import PatternMatcher
from .route_table import (
    RouteEntry,
    _allows_additional_properties,
    normalize_parameters_schema,
)
from .scoped_discovery import CALL_DEFERRED_TOOL_NAME, TARGET_ARGUMENT, find_tool

#: Framework-injected field that clients may echo back; never a tool argument.
_FRAMEWORK_FIELDS = frozenset({"toolcall_reason"})


class ArgumentValidationError(Exception):
    """The caller's arguments do not match the tool's input schema.

    The message names only the failing fields and the schema validator's
    reasons, so unlike an exception raised by the tool body it is safe to
    return to the client, which needs it to correct the call.

    Attributes:
        details: JSON-ready validation entries in the FastAPI 422 shape.
        tool_name: Tool whose arguments failed validation, or ``None``.
    """

    def __init__(
        self,
        details: list[dict[str, Any]],
        *,
        tool_name: str | None = None,
    ) -> None:
        self.details = details
        self.tool_name = tool_name
        reasons = "; ".join(
            str(item.get("msg", "")) for item in details if item.get("msg")
        )
        if tool_name is None:
            text = reasons
        elif reasons:
            text = f"Invalid arguments for tool '{tool_name}': {reasons}"
        else:
            text = f"Invalid arguments for tool '{tool_name}'"
        super().__init__(text)


def validation_details(exc: Exception) -> list[dict[str, Any]]:
    """Render a validation error as the 422 ``{"detail": [...]}`` envelope."""
    details: list[dict[str, Any]] = []
    for err in getattr(exc, "errors", []) or []:
        path = getattr(err, "path", "") or ""
        loc = ["body", *(part for part in path.split(".") if part)]
        details.append(
            {
                "loc": loc,
                "msg": getattr(err, "message", str(err)),
                "type": getattr(err, "validator", None) or "value_error",
            }
        )
    if not details:
        details.append({"loc": ["body"], "msg": str(exc), "type": "value_error"})
    return details


def _undeclared_parameter_details(
    payload: dict[str, Any],
    schema: dict[str, Any],
    message: str,
    error_type: str,
) -> list[dict[str, Any]]:
    """Return a 422 detail entry for every payload key *schema* omits."""
    if _allows_additional_properties(schema):
        return []
    declared = set((schema.get("properties") or {}).keys())
    return [
        {"loc": ["body", name], "msg": message, "type": error_type}
        for name in sorted(set(payload) - declared)
    ]


#: Keywords whose value maps names to sub-schemas; their keys are names,
#: not schema keywords, so the walker must recurse into the values only.
_SCHEMA_MAP_KEYWORDS = frozenset(
    {"properties", "patternProperties", "dependentSchemas", "$defs", "definitions"}
)


def _without_spec_regex(node: Any) -> Any:
    """Return a validation-only copy of *node* without spec regexes.

    ``pattern`` and ``patternProperties`` come from the OpenAPI document,
    not from the operator.  Running one against a request body can backtrack
    catastrophically -- ``(a+)+$`` is six characters and takes exponential
    time on a 30-character subject -- and Python's ``re`` has no timeout.
    The server must stay dependency-free, so validation ignores the
    expressions instead of executing them; the upstream API remains the
    authority for the format.  The served schema is never modified, so
    clients still see the published contract.

    Dropping ``patternProperties`` would make the keys those patterns used
    to cover look like unknown keys, so ``additionalProperties: false`` at
    that same level is relaxed to ``true``.  The relaxation is local to the
    level that carried the patterns and never descends: a nested schema
    keeps its own ``additionalProperties``.

    Args:
        node: A JSON Schema fragment, or any nested value.

    Returns:
        A new fragment.  *node* and everything under it are left untouched.
    """
    if isinstance(node, list):
        return [_without_spec_regex(item) for item in node]
    if not isinstance(node, dict):
        return node

    stripped: dict[str, Any] = {}
    for key, value in node.items():
        if key in ("pattern", "patternProperties"):
            continue
        if key in _SCHEMA_MAP_KEYWORDS and isinstance(value, dict):
            stripped[key] = {
                name: _without_spec_regex(sub) for name, sub in value.items()
            }
        else:
            stripped[key] = _without_spec_regex(value)

    if "patternProperties" in node and stripped.get("additionalProperties") is False:
        stripped["additionalProperties"] = True
    return stripped


_BOOL_TRUE = {"true", "1", "yes"}
_BOOL_FALSE = {"false", "0", "no"}


def _pre_coerce_bools(
    arguments: dict[str, Any], schema: dict[str, Any]
) -> dict[str, Any]:
    """Pre-coerce string values to booleans for bool-typed parameters.

    MCP clients may send ``"true"``/``"false"`` strings for boolean
    parameters.  ``Tool.validate_parameters`` handles int/float coercion
    but not string-to-bool, so this step converts them before validation.

    Only recognized boolean strings (true/false/1/0/yes/no) are coerced.
    Unrecognized values are left as strings so that ``validate_parameters``
    raises a proper validation error.

    Args:
        arguments: Raw arguments from the MCP client.
        schema: The tool's JSON Schema.

    Returns:
        Arguments with recognized string booleans coerced to ``bool``.
    """
    properties = schema.get("properties", {})
    result = dict(arguments)
    for key, value in result.items():
        if not isinstance(value, str):
            continue
        prop_schema = properties.get(key, {})
        prop_type = prop_schema.get("type")
        if isinstance(prop_type, list):
            non_null = [t for t in prop_type if t != "null"]
            prop_type = non_null[0] if non_null else None
        if prop_type == "boolean":
            lowered = value.lower()
            if lowered in _BOOL_TRUE:
                result[key] = True
            elif lowered in _BOOL_FALSE:
                result[key] = False
            # else: leave as string for validate_parameters to reject
    return result


def _strip_framework_fields(raw: dict[str, Any]) -> dict[str, Any]:
    """Strip framework-injected fields before validation and execution."""
    return {k: v for k, v in raw.items() if k not in _FRAMEWORK_FIELDS}


def _validate_model_arguments(
    tool: Any,
    payload: dict[str, Any],
    *,
    served_schema: dict[str, Any],
    override_active: bool,
    tool_name: str,
) -> dict[str, Any]:
    """Validate a model-backed tool and apply the served override contract."""
    if override_active:
        # The override is the contract the client was given.  Reject a key
        # it omits before the tool's model gets a chance to filter it away.
        details = _undeclared_parameter_details(
            payload,
            served_schema,
            "Extra inputs are not permitted",
            "extra_forbidden",
        )
        if details:
            raise ArgumentValidationError(details, tool_name=tool_name)

    try:
        validated = tool.validate_parameters(payload)
    except ValidationError as exc:
        raise ArgumentValidationError(
            validation_details(exc), tool_name=tool_name
        ) from exc

    if override_active and not _allows_additional_properties(served_schema):
        # The override advertised a key the tool cannot accept; the model
        # dropped it.  Reject rather than run with less than the client sent.
        # When the served schema permits additional properties, dropping them
        # is consistent with that contract.
        dropped = sorted(set(payload) - set(validated))
        if dropped:
            raise ArgumentValidationError(
                [
                    {
                        "loc": ["body", name],
                        "msg": "Parameter is not accepted by the tool",
                        "type": "unexpected_parameter",
                    }
                    for name in dropped
                ],
                tool_name=tool_name,
            )
    return validated


def _validate_proxy_arguments(
    payload: dict[str, Any],
    *,
    served_schema: dict[str, Any],
    override_active: bool,
    pattern_matcher: PatternMatcher | None,
    tool_name: str,
) -> dict[str, Any]:
    """Validate a proxy tool against its JSON Schema.

    ``TimeoutError`` and ``SpecPatternError`` from a bounded matcher propagate
    so the OpenAPI adapter can map them to its own 500 response.
    """
    # An override is operator code, so its regexes are trusted.  A proxy
    # tool's schema is derived from the spec, so its regexes are executed
    # only through a bounded matcher; without one they are stripped (see
    # ``_without_spec_regex``).
    if override_active or pattern_matcher is not None:
        validation_schema = served_schema
    else:
        validation_schema = _without_spec_regex(served_schema)
    try:
        schema_validate(payload, validation_schema, pattern_matcher=pattern_matcher)
    except SchemaValidationError as exc:
        raise ArgumentValidationError(
            validation_details(exc), tool_name=tool_name
        ) from exc

    # ``additionalProperties`` is a JSON Schema, not a boolean: ``{}`` and
    # other non-``False`` values permit extras.  Only an explicit ``False``
    # or an absent keyword forbids them.
    if not _allows_additional_properties(served_schema):
        declared = set((served_schema.get("properties") or {}).keys())
        payload = {k: v for k, v in payload.items() if k in declared}
    return payload


def _validate_deferred_target(
    route: RouteEntry,
    arguments: dict[str, Any],
    registry: Any | None,
) -> dict[str, Any]:
    """Validate the arguments a ``call_deferred`` call forwards to its target.

    Core's ``call_deferred`` invokes the target with ``_invoke_raw`` below
    the route, so without this check a target argument error only surfaces
    as a generic execution failure.  A missing or non-deferred target is
    left to core, which owns those error messages.
    """
    if getattr(route, "tool_name", None) != CALL_DEFERRED_TOOL_NAME:
        return arguments
    target_name = arguments.get(TARGET_ARGUMENT)
    if not isinstance(target_name, str) or not target_name:
        return arguments
    if registry is None:
        table = getattr(route, "_table_ref", None)
        registry = getattr(table, "registry", None)
    if registry is None:
        return arguments
    target = find_tool(registry, target_name)
    if target is None:
        return arguments
    metadata = getattr(target, "metadata", None)
    if not getattr(metadata, "defer", False):
        return arguments

    target_arguments = {
        key: value for key, value in arguments.items() if key != TARGET_ARGUMENT
    }
    name = str(getattr(target, "name", target_name))
    if getattr(target, "parameters_model", None) is not None:
        try:
            target.validate_parameters(target_arguments)
        except ValidationError as exc:
            raise ArgumentValidationError(
                validation_details(exc), tool_name=name
            ) from exc
    else:
        schema = normalize_parameters_schema(getattr(target, "parameters", None))
        try:
            schema_validate(target_arguments, _without_spec_regex(schema))
        except SchemaValidationError as exc:
            raise ArgumentValidationError(
                validation_details(exc), tool_name=name
            ) from exc
    return arguments


def validate_arguments(
    route: RouteEntry,
    raw: Any,
    *,
    pre_coerce_bools: bool = False,
    pattern_matcher: PatternMatcher | None = None,
    registry: Any | None = None,
) -> dict[str, Any]:
    """Validate call arguments and return the values for the handler.

    Signature-derived tools go through ``Tool.validate_parameters`` so the
    arguments get the same coercion and unknown-key filtering the tool
    applies when called directly.  Proxy tools (MCP / OpenAPI / LangChain,
    which have no ``parameters_model``) are checked against their own JSON
    Schema.  A ``call_deferred`` call also validates the arguments it
    forwards to its deferred target.

    When a parameter override is active, the served schema is authoritative:
    a key it does not declare is rejected before the model runs, and a key
    the model then drops is rejected too.  Without an override the model
    keeps its historical filtering behavior.

    Args:
        route: The route being called.
        raw: The decoded arguments from the client.  Tool arguments are
            named, so anything other than a JSON object is rejected.
        pre_coerce_bools: Coerce recognized boolean strings to ``bool``
            before validation (MCP clients send all values as strings).
        pattern_matcher: Optional bounded matcher, built once per request.
            When given, spec-supplied ``pattern`` / ``patternProperties``
            are enforced under its bounds; when absent they are stripped
            from the validation copy instead.
        registry: Live ``ToolRegistry`` used to resolve a ``call_deferred``
            target.  Falls back to the route table's registry when omitted.

    Returns:
        Arguments to pass to the handler.

    Raises:
        ArgumentValidationError: When the arguments fail validation.
        TimeoutError: When a spec-supplied regex exceeds the matcher bounds.
        SpecPatternError: When a spec-supplied regex does not compile.
    """
    if not isinstance(raw, dict):
        # The endpoints accept ``Annotated[Any, Body()]``, so FastAPI no
        # longer constrains the body to an object. Reject scalars, arrays
        # and null here instead of failing later inside ``.items()``.
        raise ArgumentValidationError(
            [
                {
                    "loc": ["body"],
                    "msg": "Input should be a valid dictionary or object "
                    "to extract fields from",
                    "type": "model_attributes_type",
                }
            ],
            tool_name=getattr(route, "tool_name", None),
        )

    payload = _strip_framework_fields(raw)
    served_schema = route.served_parameters_schema
    override_active = route.parameter_schema_override is not None
    if pre_coerce_bools:
        payload = _pre_coerce_bools(payload, served_schema)

    tool = route.tool
    tool_name = route.tool_name
    if getattr(tool, "parameters_model", None) is not None:
        validated = _validate_model_arguments(
            tool,
            payload,
            served_schema=served_schema,
            override_active=override_active,
            tool_name=tool_name,
        )
    else:
        validated = _validate_proxy_arguments(
            payload,
            served_schema=served_schema,
            override_active=override_active,
            pattern_matcher=pattern_matcher,
            tool_name=tool_name,
        )
    return _validate_deferred_target(route, validated, registry)
