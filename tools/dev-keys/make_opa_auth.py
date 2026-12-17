"""Create each domain's OPA tokens and the authorization policy that enforces them (platform/opa/auth/, gitignored).

OPA 1.0.0 runs with --authentication=token and --authorization=basic. Its system.authz policy (authz.rego) admits:
  - the admin token: GET and PUT/DELETE on /v1/policies, and GET /health. Only the boundary holds it, and uses it to load
    the verified policy into its OPA (fabric G1b);
  - the decision token: POST /v1/data/data_mesh/... only. The boundary uses it for every decision. Nothing can write a
    policy with it.
Anything else, including an unauthenticated call, is refused with 401. The tokens are random per run, so a rerun of
`make trust-keys` rotates them. Production uses a secret store and mounts the same two files.
"""

import json
import os
import secrets
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
OUT = REPO / "platform/opa/auth"
DOMAINS = ["accounts", "counterparties", "market-data", "risk-compliance", "transactions"]

AUTHZ = """package system.authz

import rego.v1

default allow := false

# The boundary's admin token: load and inspect policies, and check health. Nothing else.
allow if {
\tinput.identity == "__ADMIN__"
\tinput.path[0] == "v1"
\tinput.path[1] == "policies"
}

allow if {
\tinput.identity == "__ADMIN__"
\tinput.path == ["health"]
}

# The boundary's decision token: evaluate data_mesh decisions, and nothing that writes.
allow if {
\tinput.identity == "__DECISION__"
\tinput.method == "POST"
\tinput.path[0] == "v1"
\tinput.path[1] == "data"
\tinput.path[2] == "data_mesh"
}
"""


def make(domain: str, out: Path = OUT) -> dict:
    tokens = {"decision": secrets.token_urlsafe(32), "admin": secrets.token_urlsafe(32)}
    target = out / domain
    target.mkdir(parents=True, exist_ok=True)
    (target / "tokens.json").write_text(json.dumps(tokens, sort_keys=True) + "\n")
    (target / "authz.rego").write_text(
        AUTHZ.replace("__ADMIN__", tokens["admin"]).replace("__DECISION__", tokens["decision"]))
    os.chmod(target / "tokens.json", 0o644)  # the boundary's user must read it; the directory is gitignored dev material
    return tokens


def main() -> None:
    for domain in DOMAINS:
        make(domain)
    print(f"wrote OPA tokens and authorization policy for {len(DOMAINS)} domains to {OUT}")


if __name__ == "__main__":
    main()
