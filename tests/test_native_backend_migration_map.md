# Native backend test migration map

The gateway ASGI backend is removed.  FastAPI/Starlette compatibility tests
are retired; the native server must keep the behaviour they pinned.  This map
is the handoff from each removed ASGI-only case to its native equivalent.

## `tests/test_gateway_openapi_asgi.py` (removed)

| Removed ASGI case | Native coverage |
|---|---|
| `TestRouteTableToRouter` (router/prefix API) | Retired implementation-only API. Route creation is covered by `test_openapi_server_app.py::TestDynamicRoutes` and `test_openapi_backend_parity.py::TestToolRoutes`. |
| `TestCreateOpenAPIApp.test_creates_app` | `test_openapi_server_app.py::TestMetaRoutes::test_openapi_document` |
| `TestCreateOpenAPIApp.test_app_with_custom_metadata` | `test_openapi_spec.py::TestDocumentShape::test_info_is_configurable` |
| `TestDynamicOpenAPI.test_dynamic_schema_updates` | `test_openapi_server_app.py::TestDynamicRoutes` plus `test_native_backend_migration.py::test_openapi_document_tracks_disable_and_enable` |
| `TestAddToolsEndpoint` | `test_openapi_server_app.py::TestMetaRoutes::test_tools_listing_and_etag` |
| `TestFastAPITracebackLogging` | `test_openapi_server_app.py::TestToolRoutes::test_tool_exception_traceback_is_logged` (sync/async traceback, no client leak) |
| `TestAsyncValidationOffLoop` | `test_openapi_server_app.py::TestToolRoutes::test_validation_runs_off_the_event_loop` |
| `TestAddETagMiddleware` | `test_openapi_server_app.py::TestMetaRoutes::test_openapi_document_supports_conditional_get` and `test_etag_only_on_cacheable_gets` |
| `TestFastAPIBodyLimit` | `test_openapi_server_app.py::TestBodyLimit` |
| `TestFastAPIStreamedBodyLimit` | `test_openapi_server_app.py::TestStreamedToolBodies` |
| `TestBodySizeLimitMiddleware` | Retired direct ASGI middleware API; the native transport behaviour is `TestBodyLimit::test_transport_and_framework_errors_share_the_envelope`, `TestStreamedToolBodies::test_chunked_body_over_the_cap_is_a_413`, and `test_gateway_native_frontends.py::test_chunked_body_cap_returns_readable_413`. |

## `tests/test_openapi_backend_parity.py` (native matrix)

The old file required a live FastAPI backend.  It now exercises the native
HTTP contract directly with the same payloads and assertions:

| Retired comparison | Native coverage |
|---|---|
| `TestToolRoutes` | Same class, `httpserver` fixture only: result shape, validation envelope, disabled and exception behaviour |
| `TestResultShapes` and `TestToolResultEncoding` | Same classes, native response bytes only, including non-finite values, core projections and containers |
| `TestMetaRoutes` | Same class, native ETag, conditional GET, document, docs and redoc |
| `TestDisabledTool` and `TestAuth` | Same classes, native 503 and auth behaviour |

## `tests/test_openapi_spec.py`

`TestParityWithFastAPI` is replaced by `TestNativeDocumentContract`:
operation identity, parameter schemas, disabled-route omission, and the
security/response sections are asserted on the native document builder.

## `tests/test_openapi_regex_validation.py`

The `fastapi` parameter and `test_both_backends_agree_on_the_timeout_envelope`
comparison are removed.  The same timeout, budget, invalid-pattern, and
`patternProperties` cases run against `httpserver`; the timeout envelope
assertion now checks the native response directly.

## `tests/test_auth.py`

FastAPI `Depends` factory behaviour is optional-extra compatibility only.
The native authentication contract is covered by
`test_openapi_server_app.py::TestAuth` (missing/valid token),
`TestReservedClientHeaders` (401-before-header-check, reserved header 400,
unrelated header allowed), and `test_gateway_keys.py` (scoped keys).

## `tests/test_oauth_principal.py`, `tests/test_oauth_redirect.py`,
## `tests/test_openapi_oauth2.py`, `tests/test_schema_fingerprint.py`,
## `tests/test_mcp_server_http.py`

All now use real native loopback HTTP or native dispatch.  OAuth scope,
redirect, discovery, schema fingerprint, and JSON error-envelope assertions
are unchanged in substance.

## `tests/test_mcp_adapter.py` SDK transport cases

The official SDK's in-memory `Client(server)` transport and its
`subscriptions/listen` helper were removed with the official-SDK server
contract.  These behaviours are now pinned on the native transport:

| Retired SDK case | Native coverage |
|---|---|
| `TestSingleRouteResolution.test_disable_between_lookups_does_not_change_the_answer` | Same test, native `create_test_client`; the call stack check now targets the native `call_tool` path and still proves the route is read once. |
| `TestSubscriptionsListen.test_route_change_reaches_listen_stream` | Same test, real `StreamableHTTPServer.handle` subscription stream: acknowledgement plus `notifications/tools/list_changed`. |
| `TestSubscriptionsListen.test_default_ttl_is_stale_for_a_client_that_does_not_listen` | Same test, native modern `tools/list`: server emits `ttlMs=300000` and answers live state; a non-listening client can reuse the cached response. |
| `TestSubscriptionsListen.test_listen_event_invalidates_a_cached_tool_list` | Same test, native listen event then native `tools/list`; the disabled tool is gone. |
| `TestSubscriptionsListen.test_no_event_without_a_change` | Same test, native listen stream stays quiet until a route change. |
| `TestTrackableSession.test_v2_handshake_client_tracks_the_connection` | `TestTrackableSession.test_native_handshake_tracks_the_transport_context`: initialize handshake, session queue receives `notifications/tools/list_changed`, shutdown clears the transport session. |
| `TestTrackableSession.test_v2_modern_client_is_not_tracked` | `TestTrackableSession.test_modern_requests_do_not_leave_transport_context`: modern stateless call leaves no session context. |

The pure `_compat.trackable_session` structural unit tests stay unchanged.
