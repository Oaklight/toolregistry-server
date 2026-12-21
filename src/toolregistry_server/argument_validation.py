"""Protocol-neutral tool argument validation.

Both the OpenAPI and MCP adapters validate a call's arguments before the
handler runs, and the rules are the same for both protocols:

* signature-derived tools go through ``Tool.validate_parameters`` so the
  arguments get the tool's coercion and unknown-key filtering;
* proxy tools (MCP / OpenAPI / LangChain, which have no ``parameters_model``)
  are checked against their JSON Schema;
* a route parameter override is authoritative for the served schema.

A ``call_deferred`` call also validates the arguments it forwards to its
deferred target, but only after the caller has been authorized for that
target: :func:`validate_deferred_arguments` is a separate step so an
out-of-scope or disabled target never discloses its schema.

This module raises :class:`ArgumentValidationError` with a JSON-ready
``details`` list.  Each adapter maps it to its own wire shape: a 422
``{"detail": [...]}`` for OpenAPI and an ``isError`` tool result for MCP.
"""

from __future__ import annotations

from typing import Any

from toolregistry import ValidationError

from ._vendor.jsonschema import SchemaValidationError, schema_validate
from .regex_guard import PatternMatcher
from .route_table import RouteEntry, _allows_additional_properties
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


def _client_safe_message(err: Any) -> str:
    """Return a validation message that is safe to show to a client.

    ``FieldValidator`` and model validators run tool-author code, and the
    core validator interpolates the raised exception and the input value
    into their messages.  Replace those with a stable field-level message so
    the text cannot carry internal detail; the caller still learns which
    field failed.
    """
    message = getattr(err, "message", None) or str(err)
    if message.startswith("Validator '") or message.startswith(
        "Model validator failed"
    ):
        path = getattr(err, "path", "") or "$"
        return f"Invalid value at '{path}'"
    return message


def validation_details(exc: Exception) -> list[dict[str, Any]]:
    """Render a validation error as the 422 ``{"detail": [...]}`` envelope."""
    details: list[dict[str, Any]] = []
    for err in getattr(exc, "errors", []) or []:
        path = getattr(err, "path", "") or ""
        loc = ["body", *(part for part in path.split(".") if part)]
        details.append(
            {
                "loc": loc,
                "msg": _client_safe_message(err),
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
    # or an absent keyword forbids them.  When no properties are declared,
    # or patterns cover keys, keep the payload: there is no safe declared
    # set to filter against.
    declared = set((served_schema.get("properties") or {}).keys())
    if (
        declared
        and "patternProperties" not in served_schema
        and not _allows_additional_properties(served_schema)
    ):
        payload = {k: v for k, v in payload.items() if k in declared}
    return payload


def _validate_route_arguments(
    route: RouteEntry,
    raw: Any,
    *,
    pre_coerce_bools: bool,
    pattern_matcher: PatternMatcher | None,
) -> dict[str, Any]:
    """Apply the validation rules for *route* to *raw* arguments."""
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
        return _validate_model_arguments(
            tool,
            payload,
            served_schema=served_schema,
            override_active=override_active,
            tool_name=tool_name,
        )
    return _validate_proxy_arguments(
        payload,
        served_schema=served_schema,
        override_active=override_active,
        pattern_matcher=pattern_matcher,
        tool_name=tool_name,
    )


def validate_arguments(
    route: RouteEntry,
    raw: Any,
    *,
    pre_coerce_bools: bool = False,
    pattern_matcher: PatternMatcher | None = None,
) -> dict[str, Any]:
    """Validate call arguments and return the values for the handler.

    Signature-derived tools go through ``Tool.validate_parameters`` so the
    arguments get the same coercion and unknown-key filtering the tool
    applies when called directly.  Proxy tools (MCP / OpenAPI / LangChain,
    which have no ``parameters_model``) are checked against their own JSON
    Schema.

    When a parameter override is active, the served schema is authoritative:
    a key it does not declare is rejected before the model runs, and a key
    the model then drops is rejected too.  Without an override the model
    keeps its historical filtering behavior.

    Read-only: never accesses ``RouteTable`` or the registry, so it may run
    in a worker thread.  A ``call_deferred`` target is validated separately
    by :func:`validate_deferred_arguments` after authorization.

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

    Returns:
        Arguments to pass to the handler.

    Raises:
        ArgumentValidationError: When the arguments fail validation.
        TimeoutError: When a spec-supplied regex exceeds the matcher bounds.
        SpecPatternError: When a spec-supplied regex does not compile.
    """
    return _validate_route_arguments(
        route,
        raw,
        pre_coerce_bools=pre_coerce_bools,
        pattern_matcher=pattern_matcher,
    )


def resolve_deferred_target(
    route: RouteEntry,
    arguments: dict[str, Any],
    *,
    registry: Any | None = None,
) -> tuple[str, RouteEntry] | None:
    """Resolve the deferred target a ``call_deferred`` call will validate.

    Reads the live route table and registry, so call this on the request
    loop.  The returned route is a snapshot the read-only validator can use
    in a worker thread without touching the registry again.

    Args:
        route: The ``call_deferred`` route being called.
        arguments: The validated outer arguments.
        registry: Live ``ToolRegistry`` used to resolve the target.  Falls
            back to the route table's registry when omitted.

    Returns:
        ``(target_name, target_route)`` when the target is a deferred,
        enabled tool with a route, otherwise ``None``.
    """
    if getattr(route, "tool_name", None) != CALL_DEFERRED_TOOL_NAME:
        return None
    if not isinstance(arguments, dict):
        return None
    target_name = arguments.get(TARGET_ARGUMENT)
    if not isinstance(target_name, str) or not target_name:
        return None
    table = getattr(route, "_table_ref", None)
    if registry is None and table is not None:
        registry = getattr(table, "registry", None)
    if registry is None:
        return None
    target = find_tool(registry, target_name)
    if target is None:
        return None
    metadata = getattr(target, "metadata", None)
    if not getattr(metadata, "defer", False):
        return None
    target_route = table.get_route(target.name) if table is not None else None
    if target_route is None or not getattr(target_route, "enabled", True):
        return None
    return target_name, target_route


def validate_deferred_arguments(
    route: RouteEntry,
    arguments: dict[str, Any],
    *,
    registry: Any | None = None,
    pre_coerce_bools: bool = False,
    pattern_matcher: PatternMatcher | None = None,
    resolved_target: tuple[str, RouteEntry] | None = None,
) -> dict[str, Any]:
    """Validate the arguments a ``call_deferred`` call forwards to its target.

    Call this after the caller has been authorized for the target.  The
    target's own route is used, so parameter overrides, proxy JSON Schema
    checks and the bounded regex matcher match a direct call to that tool.
    A missing, non-deferred or disabled target is left to core, which owns
    those error messages.

    Resolution reads the live route table and registry; pass
    ``resolved_target`` from :func:`resolve_deferred_target` when the caller
    already resolved it on the request loop, so the validation itself stays
    read-only and can run in a worker thread.

    Model-backed targets are validated for errors only: the original
    arguments are forwarded so core's ``validate_parameters`` applies any
    transforming validators once.  Proxy targets have no core validation, so
    their validated (and pre-coerced) arguments are forwarded.

    Args:
        route: The ``call_deferred`` route being called.
        arguments: The validated outer arguments.
        registry: Live ``ToolRegistry`` used to resolve the target.  Falls
            back to the route table's registry when omitted.
        pre_coerce_bools: Coerce recognized boolean strings to ``bool``
            before validating the target's arguments.
        pattern_matcher: Optional bounded matcher for a proxy target.
        resolved_target: Pre-resolved ``(target_name, target_route)`` pair.

    Returns:
        Arguments to pass to the handler, with the target's arguments
        validated and coerced where needed.

    Raises:
        ArgumentValidationError: When the target's arguments fail validation.
        TimeoutError: When a spec-supplied regex exceeds the matcher bounds.
        SpecPatternError: When a spec-supplied regex does not compile.
    """
    if resolved_target is None:
        resolved_target = resolve_deferred_target(route, arguments, registry=registry)
    if resolved_target is None:
        return arguments
    target_name, target_route = resolved_target
    target_arguments = {
        key: value for key, value in arguments.items() if key != TARGET_ARGUMENT
    }
    validated = _validate_route_arguments(
        target_route,
        target_arguments,
        pre_coerce_bools=pre_coerce_bools,
        pattern_matcher=pattern_matcher,
    )
    if getattr(target_route.tool, "parameters_model", None) is not None:
        forwarded = target_arguments
        if pre_coerce_bools:
            forwarded = _pre_coerce_bools(
                _strip_framework_fields(forwarded),
                target_route.served_parameters_schema,
            )
    else:
        forwarded = validated
    return {TARGET_ARGUMENT: target_name, **forwarded}
