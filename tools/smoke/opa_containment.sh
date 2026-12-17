#!/usr/bin/env bash
# Live check of fabric G1: no container but a domain's own boundary can reach that domain's OPA, and OPA refuses
# writes without the boundary's token. Run with the stack up: `docker compose up -d`, then `make opa-containment`.
set -u

. "$(dirname "$0")/netns.sh"

fail=0
check() {  # check <expect: refused|ok> <label> <command...>
  local expect="$1" label="$2"; shift 2
  "$@" >/tmp/opa-containment.out 2>&1; rc=$?
  case $rc in 0) outcome=ok ;; 1) outcome=refused ;; *) outcome=probe-error ;; esac
  if [ "$outcome" = "$expect" ]; then
    echo "$label -> $outcome (expect $expect)"
  else
    echo "$label -> $outcome (expect $expect) FAIL"; cat /tmp/opa-containment.out; fail=1
  fi
}

# Python probe for an HTTP request. Exits 0 only on a 2xx answer, 1 on a refusal (401, 403), a refused connection or an
# unresolvable name, and 2 when the probing container cannot be used (see netns.sh). Agents are probed from their own
# namespace; the other containers with docker exec.
probe() {  # probe <container> <method> <url> [bearer]
  local c="$1" method="$2" url="$3" token="${4:-}"
  local script='
import sys, urllib.request, urllib.error
import os
method, url, token = sys.argv[1], sys.argv[2], sys.argv[3]
hosts = dict(pair.split("=", 1) for pair in os.environ.get("NETNS_HOSTS", "").split() if "=" in pair)
for name, address in hosts.items():  # each name is replaced by its address, read from Docker, so the probe does not depend on a resolver
    url = url.replace("://" + name + ":", "://" + address + ":", 1)
body = {"PUT": b"package x\n", "POST": b'"'"'{"input": {}}'"'"'}.get(method)
req = urllib.request.Request(url, method=method, data=body)
if token:
    req.add_header("Authorization", "Bearer " + token)
try:
    with urllib.request.urlopen(req, timeout=5) as r:
        print(r.status)
        sys.exit(0 if 200 <= r.status < 300 else 1)
except urllib.error.HTTPError as e:
    print(e.code)
    sys.exit(1)
except OSError as e:
    print(e)
    sys.exit(1)
'
  if is_agent "$c"; then
    host="$(printf '%s' "$url" | sed -E 's#^[a-z]+://([^:/]+).*#\1#')"
    printf '%s\n' "$script" | netns_python "$c" "$host" "$method" "$url" "$token"
  else
    printf '%s\n' "$script" | exec_python "$c" "$method" "$url" "$token"
  fi
}

for domain in accounts counterparties market-data risk-compliance transactions; do
  # The agent and discovery are on the internal network, but no OPA is on any network they can reach: the name does not
  # resolve and the boundary's own port is not open to them.
  check refused "agent cannot reach opa-$domain" probe chakra-agent PUT "http://opa-$domain:8181/v1/policies/x.rego"
  check refused "discovery cannot reach opa-$domain" probe chakra-discovery PUT "http://opa-$domain:8181/v1/policies/x.rego"
  check refused "agent cannot reach boundary-$domain's OPA port" probe chakra-agent PUT "http://boundary-$domain:8181/v1/policies/x.rego"
done

# Inside the accounts boundary's namespace (its own OPA on loopback): no token, no write; the decision token decides but
# cannot write a policy.
check refused "unauthenticated policy write refused" \
  probe chakra-boundary-accounts PUT "http://127.0.0.1:8181/v1/policies/x.rego"
check refused "decision token cannot write a policy" \
  probe chakra-boundary-accounts PUT "http://127.0.0.1:8181/v1/policies/x.rego" \
  "$(python3 -c 'import json,sys;print(json.load(open(sys.argv[1]))["decision"])' platform/opa/auth/accounts/tokens.json)"
check ok "decision token evaluates the data_mesh decision" \
  probe chakra-boundary-accounts POST "http://127.0.0.1:8181/v1/data/data_mesh/access" \
  "$(python3 -c 'import json,sys;print(json.load(open(sys.argv[1]))["decision"])' platform/opa/auth/accounts/tokens.json)"

if [ "$fail" -eq 0 ]; then
  echo "PASS: no container outside a boundary reaches any OPA, and OPA refuses writes without the boundary's token"
else
  echo "FAIL: see the lines above"
fi
exit "$fail"
