"""The shared core (fabric G5): the ontology, its shapes, and the identity parameters a boundary runs with.

The core is signed as its own package, `core`, under the core steward's key (a key separate from the platform's
guardrails key), with the prefix ontology/. A boundary validates writes against the core and the shapes in its image,
so it compares both with the verified package on admit and on each pull, the way it compares its trust. The identity
parameters are the ones the boundary's identity code runs with: its IdP issuer and audience, and the customer-IRI rule.
"""
import json
import re
from pathlib import Path
from typing import Dict, Optional

CORE_PREFIX = "ontology/"
IDENTITY_PATH = "ontology/identity-params.json"
CORE_ONTOLOGY = "semantics/core/fintech-core.ttl"
SHAPES_DIR = "semantics/shapes"

# The customer-IRI rule the identity code implements (shared/semantic/identity.py). The golden vectors in
# semantics/core/identity-vectors.json pin it, so a changed rule is a changed core.
IRI_RULE = "hmac-sha256(normalize(email) + '|' + normalize(kyc_id))"

# The values the dev stack runs with. A boundary compares its own configured values with the signed ones.
DEV_IDP_ISSUER = "http://dev-idp:8090"
DEV_AUDIENCE = "data-mesh"


def identity_params(idp_issuer: str, audience: str) -> dict:
    """What a boundary's identity code runs with. Never the HMAC key: that stays with the boundary that mints."""
    return {"idp_issuer": idp_issuer, "audience": audience, "principal_claim": "sub",
            "customer_iri": {"rule": IRI_RULE, "key_in_bundle": False}}


def identity_params_bytes(params: dict) -> bytes:
    return (json.dumps(params, sort_keys=True) + "\n").encode()


def core_version(core_ttl: str) -> str:
    match = re.search(r'owl:versionInfo\s+"([^"]+)"', core_ttl)
    if not match:
        raise ValueError("the core ontology has no owl:versionInfo")
    return match.group(1)


def version_bytes(core_ttl: str) -> bytes:
    return (json.dumps({"core": core_version(core_ttl)}, sort_keys=True) + "\n").encode()


def core_files(repo: Path) -> Dict[str, bytes]:
    """Every file the core package signs, keyed by bundle path."""
    repo = Path(repo)
    core = (repo / CORE_ONTOLOGY).read_text()
    files = {"ontology/fintech-core.ttl": core.encode(), "ontology/version.json": version_bytes(core)}
    for path in sorted((repo / SHAPES_DIR).glob("*.ttl")):
        files[f"ontology/shapes/{path.name}"] = path.read_bytes()
    files[IDENTITY_PATH] = identity_params_bytes(identity_params(DEV_IDP_ISSUER, DEV_AUDIENCE))
    return files
