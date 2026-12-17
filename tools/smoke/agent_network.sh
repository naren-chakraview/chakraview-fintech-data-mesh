#!/usr/bin/env bash
# Live check of fabric G4: the agents sit on their own network, which reaches only the boundaries' mTLS listeners and the
# dev IdP that issues their tokens. Storage, the audit index, discovery, the gateway and Fuseki refuse from both agents.
# Run with the stack up: `docker compose up -d`, then `make agent-network`.
set -u
. "$(dirname "$0")/netns.sh"

fail=0
# A TCP connect from the agent's own network namespace. Exit 0: accepted. Exit 1: refused, timed out or unresolvable.
# Anything else is a failed probe, never counted as a refusal.
tcp() {  # tcp <agent container> <host> <port>
  netns_python "$1" "$2" "$2" "$3" <<'PY'
import os, socket, sys
hosts = dict(pair.split("=", 1) for pair in os.environ.get("NETNS_HOSTS", "").split() if "=" in pair)
name, port = sys.argv[1], int(sys.argv[2])
try:
    socket.create_connection((hosts.get(name, name), port), timeout=5).close()
except OSError as exc:
    print(exc)
    sys.exit(1)
PY
}

check() {  # check <expect: refused|ok> <label> <agent container> <host> <port>
  local expect="$1" label="$2"; shift 2
  tcp "$@" >/tmp/agent-network.out 2>&1; rc=$?
  case $rc in 0) outcome=ok ;; 1) outcome=refused ;; *) outcome=probe-error ;; esac
  if [ "$outcome" = "$expect" ]; then
    echo "$label -> $outcome (expect $expect)"
  else
    echo "$label -> $outcome (expect $expect) FAIL"; cat /tmp/agent-network.out; fail=1
  fi
}

for agent in chakra-agent chakra-onboarding-agent; do
  check refused "$agent cannot reach postgres" "$agent" postgres 5432
  check refused "$agent cannot reach minio" "$agent" minio 9000
  check refused "$agent cannot reach the iceberg catalog" "$agent" iceberg-catalog 8181
  check refused "$agent cannot reach elasticsearch (the audit index)" "$agent" elasticsearch 9200
  check refused "$agent cannot reach discovery" "$agent" discovery 8443
  check refused "$agent cannot reach the gateway" "$agent" gateway 8443
  check refused "$agent cannot reach fuseki" "$agent" risk-compliance-fuseki 3030
  check ok "$agent reaches the dev IdP that issues its token" "$agent" dev-idp 8090
  check ok "$agent reaches the accounts boundary's mTLS listener" "$agent" boundary-accounts 8444
done

if [ "$fail" -eq 0 ]; then
  echo "PASS: the agents reach only the boundaries and the IdP; storage, the audit index and the gateway are unreachable"
else
  echo "FAIL: see the lines above"
fi
exit "$fail"
