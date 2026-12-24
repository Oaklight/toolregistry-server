#!/usr/bin/env bash
# End-to-end check for the native four-frontend gateway demo.
#
# Usage:
#   ./walkthrough.sh [BASE_URL] [ADMIN_TOKEN]
#
# Defaults: http://127.0.0.1:8000 and demo-admin. Requires curl and python3.
# Set GATEWAY_LOG to copy the server log into preserved failure artifacts.
set -euo pipefail

BASE="${1:-http://127.0.0.1:8000}"
ADMIN="${2:-demo-admin}"
TMP="$(mktemp -d)"
SSE_PID=""

cleanup() {
	status=$?
	trap - EXIT
	if [ -n "$SSE_PID" ]; then
		kill "$SSE_PID" 2>/dev/null || true
		wait "$SSE_PID" 2>/dev/null || true
	fi
	if [ "$status" -eq 0 ]; then
		rm -rf "$TMP"
	else
		if [ -n "${GATEWAY_LOG:-}" ] && [ -f "$GATEWAY_LOG" ]; then
			cp "$GATEWAY_LOG" "$TMP/gateway.log" 2>/dev/null || true
		fi
		echo "Walkthrough artifacts preserved in $TMP" >&2
	fi
	exit "$status"
}
trap cleanup EXIT

fail() {
	echo "FAIL: $*" >&2
	exit 1
}

json_field() {
	python3 -I -c 'import json,sys; print(json.load(sys.stdin)[sys.argv[1]])' "$1"
}

request() {
	local method="$1" path="$2" token="${3:-}" data="${4:-}" output="$5"
	local args=(-sS -o "$output" -w '%{http_code}' -X "$method")
	if [ -n "$token" ]; then
		args+=(-H "Authorization: Bearer $token")
	fi
	if [ -n "$data" ]; then
		args+=(-H 'Content-Type: application/json' -d "$data")
	fi
	curl "${args[@]}" "$BASE$path"
}

# Extract one JSON-RPC response from streamable HTTP or a living SSE stream.
extract_event() {
	python3 -I - "$1" "$2" "$3" <<'PY'
import json
import sys
from pathlib import Path

source, request_id, destination = sys.argv[1:]
try:
    lines = Path(source).read_text().splitlines()
except FileNotFoundError:
    raise SystemExit(1)

data = []
for line in [*lines, ""]:
    if line.startswith("data:"):
        data.append(line[5:].lstrip())
        continue
    if line.strip() or not data:
        continue
    raw, data = "\n".join(data), []
    try:
        payload = json.loads(raw)
    except (TypeError, ValueError):
        continue
    if not isinstance(payload, dict) or str(payload.get("id")) != request_id:
        continue
    Path(destination).write_text(json.dumps(payload))
    raise SystemExit(0)
raise SystemExit(1)
PY
}

sse_endpoint() {
	python3 -I - "$1" <<'PY'
import sys
from pathlib import Path

try:
    lines = Path(sys.argv[1]).read_text().splitlines()
except FileNotFoundError:
    raise SystemExit(1)
event = ""
for line in lines:
    if line.startswith("event:"):
        event = line[6:].strip()
    elif line.startswith("data:") and event == "endpoint":
        print(line[5:].strip())
        raise SystemExit(0)
raise SystemExit(1)
PY
}

check_json() {
	python3 -I - "$1" "$2" <<'PY'
import json
import sys
from pathlib import Path

payload = json.loads(Path(sys.argv[1]).read_text())
mode = sys.argv[2]
if mode == "mcp-result":
    if "error" in payload or "result" not in payload:
        raise SystemExit(f"invalid MCP response: {payload}")
elif mode == "mcp-list":
    tools = payload.get("result", {}).get("tools", [])
    if not any(isinstance(tool, dict) and tool.get("name") == "echo" for tool in tools):
        raise SystemExit("echo missing from MCP tools/list")
elif mode == "mcp-call":
    result = payload.get("result", {})
    content = result.get("content", [])
    if result.get("isError") is not False or not any(
        isinstance(block, dict) and block.get("text") == "hello"
        for block in content
    ):
        raise SystemExit(f"unexpected MCP tools/call result: {payload}")
elif mode == "openapi-list":
    tools = payload.get("tools", [])
    if not any(isinstance(tool, dict) and tool.get("name") == "echo" for tool in tools):
        raise SystemExit("echo missing from OpenAPI tools")
elif mode == "openapi-call":
    if payload != "hello":
        raise SystemExit(f"unexpected OpenAPI echo result: {payload!r}")
else:
    raise SystemExit(f"unknown check mode: {mode}")
PY
}

mcp_post() {
	local key="$1" sid="$2" data="$3" body="$4" headers="$5"
	local args=(
		-sS -D "$headers" -o "$body" -w '%{http_code}' -X POST
		-H "Authorization: Bearer $key"
		-H 'Content-Type: application/json'
		-H 'Accept: application/json, text/event-stream'
	)
	if [ -n "$sid" ]; then
		args+=(-H "Mcp-Session-Id: $sid" -H 'MCP-Protocol-Version: 2025-11-25')
	fi
	curl "${args[@]}" -d "$data" "$BASE/mcp"
}

sse_post() {
	local key="$1" data="$2" output="$3"
	curl -sS -o "$output" -w '%{http_code}' -X POST \
		-H "Authorization: Bearer $key" \
		-H 'Content-Type: application/json' \
		-d "$data" "$SSE_URL"
}

wait_legacy_event() {
	local request_id="$1" destination="$2"
	for _ in $(seq 1 50); do
		if extract_event "$TMP/sse.stream" "$request_id" "$destination" 2>/dev/null; then
			return 0
		fi
		kill -0 "$SSE_PID" 2>/dev/null || return 1
		sleep 0.1
	done
	return 1
}

echo "0. wait for the native gateway"
ready=0
code=none
for _ in $(seq 1 50); do
	code="$(request GET /admin/api/info '' '' "$TMP/ready.json")" || code=000
	if [ "$code" = 401 ]; then
		ready=1
		break
	fi
	sleep 0.1
done
[ "$ready" -eq 1 ] || fail "gateway not ready at $BASE (last admin status $code)"

echo "1. OpenAPI requires a client key"
code="$(request GET /openapi/tools '' '' "$TMP/unauth.json")" || fail "OpenAPI request failed"
[ "$code" = 401 ] || fail "unauthenticated list returned $code"

echo "2. admin API requires the operator token"
code="$(request GET /admin/api/info '' '' "$TMP/admin-unauth.json")" || fail "admin request failed"
[ "$code" = 401 ] || fail "unauthenticated admin returned $code"
code="$(request GET /admin/api/info wrong-token '' "$TMP/admin-wrong.json")" || fail "admin request failed"
[ "$code" = 401 ] || fail "wrong operator token returned $code"
code="$(request GET /admin/api/info "$ADMIN" '' "$TMP/admin-info.json")" || fail "admin request failed"
[ "$code" = 200 ] || fail "operator admin returned $code"

echo "3. create a client key"
code="$(request POST /admin/ext/gateway/keys "$ADMIN" \
	'{"label":"walkthrough","scopes":["default"]}' "$TMP/key.json")" || fail "key creation request failed"
[ "$code" = 201 ] || fail "create key returned $code: $(cat "$TMP/key.json")"
KEY="$(json_field secret <"$TMP/key.json")" || fail "key response lacked secret"
KEY_ID="$(json_field id <"$TMP/key.json")" || fail "key response lacked id"
[ -n "$KEY" ] && [ -n "$KEY_ID" ] || fail "key response lacked secret or id"

echo "4. a blank key label is rejected"
code="$(request POST /admin/ext/gateway/keys "$ADMIN" '{"label":"   "}' "$TMP/blank.json")" || fail "blank-label request failed"
[ "$code" = 400 ] || fail "blank label returned $code"

echo "5. list and call a tool over OpenAPI"
code="$(request GET /openapi/tools "$KEY" '' "$TMP/tools.json")" || fail "OpenAPI list request failed"
[ "$code" = 200 ] || fail "OpenAPI list returned $code"
check_json "$TMP/tools.json" openapi-list || fail "OpenAPI list did not contain echo"
code="$(request POST /openapi/tools/default/echo "$KEY" '{"text":"hello"}' "$TMP/echo.json")" || fail "OpenAPI call request failed"
[ "$code" = 200 ] || fail "OpenAPI call returned $code"
check_json "$TMP/echo.json" openapi-call || fail "OpenAPI echo returned $(cat "$TMP/echo.json")"

echo "6. initialize, list, and call over MCP streamable HTTP"
INIT='{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-11-25","capabilities":{},"clientInfo":{"name":"walkthrough","version":"0"}}}'
code="$(mcp_post "$KEY" '' "$INIT" "$TMP/mcp-init.sse" "$TMP/mcp-init.headers")" || fail "MCP initialize request failed"
[ "$code" = 200 ] || fail "MCP initialize returned $code: $(cat "$TMP/mcp-init.sse")"
MCP_SID="$(awk 'tolower($1) == "mcp-session-id:" {gsub(/\r/, "", $2); print $2}' "$TMP/mcp-init.headers")"
[ -n "$MCP_SID" ] || fail "no Mcp-Session-Id header"
extract_event "$TMP/mcp-init.sse" 1 "$TMP/mcp-init.json" || fail "MCP initialize event missing"
check_json "$TMP/mcp-init.json" mcp-result || fail "MCP initialize failed"
NOTIFY='{"jsonrpc":"2.0","method":"notifications/initialized","params":{}}'
code="$(mcp_post "$KEY" "$MCP_SID" "$NOTIFY" "$TMP/mcp-initialized.body" "$TMP/mcp-initialized.headers")" || fail "MCP initialized request failed"
[ "$code" = 202 ] || fail "MCP initialized returned $code"
LIST='{"jsonrpc":"2.0","id":2,"method":"tools/list","params":{}}'
code="$(mcp_post "$KEY" "$MCP_SID" "$LIST" "$TMP/mcp-list.sse" "$TMP/mcp-list.headers")" || fail "MCP list request failed"
[ "$code" = 200 ] || fail "MCP list returned $code"
extract_event "$TMP/mcp-list.sse" 2 "$TMP/mcp-list.json" || fail "MCP list event missing"
check_json "$TMP/mcp-list.json" mcp-list || fail "echo missing over MCP"
CALL='{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"echo","arguments":{"text":"hello"}}}'
code="$(mcp_post "$KEY" "$MCP_SID" "$CALL" "$TMP/mcp-call.sse" "$TMP/mcp-call.headers")" || fail "MCP call request failed"
[ "$code" = 200 ] || fail "MCP call returned $code"
extract_event "$TMP/mcp-call.sse" 3 "$TMP/mcp-call.json" || fail "MCP call event missing"
check_json "$TMP/mcp-call.json" mcp-call || fail "echo call failed over MCP"

echo "7. initialize, list, and call over legacy MCP SSE"
curl -sS -N -D "$TMP/sse.headers" -o "$TMP/sse.stream" \
	-H "Authorization: Bearer $KEY" -H 'Accept: text/event-stream' \
	"$BASE/sse" &
SSE_PID=$!
SSE_ENDPOINT=""
for _ in $(seq 1 50); do
	SSE_ENDPOINT="$(sse_endpoint "$TMP/sse.stream" 2>/dev/null)" || SSE_ENDPOINT=""
	[ -n "$SSE_ENDPOINT" ] && break
	kill -0 "$SSE_PID" 2>/dev/null || fail "legacy SSE stream exited before endpoint"
	sleep 0.1
done
[ -n "$SSE_ENDPOINT" ] || fail "no legacy SSE endpoint event"
grep -Eq '^HTTP/[0-9.]+ 200' "$TMP/sse.headers" || fail "legacy SSE stream did not return 200"
case "$SSE_ENDPOINT" in
http://* | https://*) SSE_URL="$SSE_ENDPOINT" ;;
/*) SSE_URL="$BASE$SSE_ENDPOINT" ;;
*) fail "invalid legacy SSE endpoint: $SSE_ENDPOINT" ;;
esac
LEGACY_INIT='{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2024-11-05","capabilities":{},"clientInfo":{"name":"walkthrough","version":"0"}}}'
code="$(sse_post "$KEY" "$LEGACY_INIT" "$TMP/sse-init-post.body")" || fail "legacy initialize POST failed"
[ "$code" = 202 ] || fail "legacy initialize POST returned $code"
wait_legacy_event 1 "$TMP/sse-init.json" || fail "legacy initialize event missing"
check_json "$TMP/sse-init.json" mcp-result || fail "legacy initialize failed"
code="$(sse_post "$KEY" "$NOTIFY" "$TMP/sse-initialized-post.body")" || fail "legacy initialized POST failed"
[ "$code" = 202 ] || fail "legacy initialized POST returned $code"
code="$(sse_post "$KEY" "$LIST" "$TMP/sse-list-post.body")" || fail "legacy list POST failed"
[ "$code" = 202 ] || fail "legacy list POST returned $code"
wait_legacy_event 2 "$TMP/sse-list.json" || fail "legacy list event missing"
check_json "$TMP/sse-list.json" mcp-list || fail "echo missing over legacy SSE"
code="$(sse_post "$KEY" "$CALL" "$TMP/sse-call-post.body")" || fail "legacy call POST failed"
[ "$code" = 202 ] || fail "legacy call POST returned $code"
wait_legacy_event 3 "$TMP/sse-call.json" || fail "legacy call event missing"
check_json "$TMP/sse-call.json" mcp-call || fail "echo call failed over legacy SSE"
code="$(curl -sS -o "$TMP/sse-delete.body" -w '%{http_code}' -X DELETE \
	-H "Authorization: Bearer $KEY" "$SSE_URL")" || fail "legacy SSE DELETE failed"
[ "$code" = 200 ] || fail "legacy SSE DELETE returned $code"
wait "$SSE_PID" || fail "legacy SSE stream did not close cleanly"
SSE_PID=""

echo "8. disable OpenAPI and expect 404 while MCP keeps working"
code="$(request PATCH /admin/ext/gateway/frontends/openapi "$ADMIN" '{"enabled":false}' "$TMP/disable.json")" || fail "disable frontend request failed"
[ "$code" = 200 ] || fail "disable frontend returned $code"
code="$(request GET /openapi/tools "$KEY" '' "$TMP/disabled.json")" || fail "disabled frontend request failed"
[ "$code" = 404 ] || fail "disabled frontend returned $code"
LIST_AFTER_DISABLE='{"jsonrpc":"2.0","id":4,"method":"tools/list","params":{}}'
code="$(mcp_post "$KEY" "$MCP_SID" "$LIST_AFTER_DISABLE" "$TMP/mcp-disabled.sse" "$TMP/mcp-disabled.headers")" || fail "MCP request while OpenAPI is disabled failed"
[ "$code" = 200 ] || fail "MCP returned $code while OpenAPI is disabled"
extract_event "$TMP/mcp-disabled.sse" 4 "$TMP/mcp-disabled.json" || fail "MCP event missing while OpenAPI is disabled"
check_json "$TMP/mcp-disabled.json" mcp-list || fail "MCP unavailable while OpenAPI is off"

echo "9. re-enable OpenAPI"
code="$(request PATCH /admin/ext/gateway/frontends/openapi "$ADMIN" '{"enabled":true}' "$TMP/enable.json")" || fail "re-enable frontend request failed"
[ "$code" = 200 ] || fail "re-enable frontend returned $code"
code="$(request GET /openapi/tools "$KEY" '' "$TMP/reenabled.json")" || fail "re-enabled frontend request failed"
[ "$code" = 200 ] || fail "re-enabled frontend returned $code"

echo "10. revoke the key and expect 401"
code="$(request POST "/admin/ext/gateway/keys/$KEY_ID/revoke" "$ADMIN" '{}' "$TMP/revoke.json")" || fail "revoke request failed"
[ "$code" = 200 ] || fail "revoke returned $code"
code="$(request GET /openapi/tools "$KEY" '' "$TMP/revoked.json")" || fail "revoked OpenAPI request failed"
[ "$code" = 401 ] || fail "revoked key returned $code on OpenAPI"
code="$(mcp_post "$KEY" "$MCP_SID" "$LIST" "$TMP/mcp-revoked.body" "$TMP/mcp-revoked.headers")" || fail "revoked MCP request failed"
[ "$code" = 401 ] || fail "revoked key returned $code on MCP"

echo "PASS"
