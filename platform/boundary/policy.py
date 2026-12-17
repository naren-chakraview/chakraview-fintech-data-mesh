"""OPA decisions for the boundary, and the policy revisions written to every audit record."""

import hashlib
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

import httpx

from governance.opa_auth import decision_headers

DEFAULT_OPA_DECISION_URL = "http://opa:8181/v1/data/data_mesh/access"
DEFAULT_OPA_MASKING_URL = "http://opa:8181/v1/data/data_mesh/access/masking_strategy"
DEFAULT_OPA_WRITE_URL = "http://opa:8181/v1/data/data_mesh/access/write_outcome"


class OPAError(Exception):
    """OPA gave no valid decision. The caller must deny."""


@dataclass(frozen=True)
class OpaUrls:
    """The three OPA endpoints one boundary asks. Each boundary holds its own, so several boundaries can run in one
    process, each deciding against its own domain's OPA. `from_env` is the single-process default."""

    decision: str
    write: str
    masking: str

    @classmethod
    def from_env(cls) -> "OpaUrls":
        return cls(
            decision=os.getenv("OPA_DECISION_URL", DEFAULT_OPA_DECISION_URL),
            write=os.getenv("OPA_WRITE_URL", DEFAULT_OPA_WRITE_URL),
            masking=os.getenv("OPA_MASKING_URL", DEFAULT_OPA_MASKING_URL),
        )

    @classmethod
    def for_base(cls, base: str) -> "OpaUrls":
        """From one OPA base URL, such as http://opa-accounts:8181."""
        root = f"{base.rstrip('/')}/v1/data/data_mesh/access"
        return cls(decision=root, write=f"{root}/write_outcome", masking=f"{root}/masking_strategy")


@dataclass(frozen=True)
class Decision:
    allow: bool
    requires_approval: bool


async def decide(
    policy_input: dict,
    *,
    url: Optional[str] = None,
    transport: Optional[httpx.AsyncBaseTransport] = None,
) -> Decision:
    """Evaluate data_mesh/access. Anything other than two booleans is an error, never a default.

    With no url, the URL is read from OPA_DECISION_URL at call time. A boundary always passes its own URL.
    """
    url = url or os.getenv("OPA_DECISION_URL", DEFAULT_OPA_DECISION_URL)
    try:
        async with httpx.AsyncClient(timeout=2.0, transport=transport) as client:
            response = await client.post(url, json={"input": policy_input}, headers=decision_headers())
    except httpx.HTTPError as exc:
        raise OPAError(f"OPA unreachable: {exc}") from exc

    if response.status_code != 200:
        raise OPAError(f"OPA returned HTTP {response.status_code}")
    try:
        result = response.json()["result"]
    except (ValueError, KeyError, TypeError) as exc:
        raise OPAError("OPA response has no result") from exc

    if not isinstance(result, dict) or not (
        isinstance(result.get("allow"), bool) and isinstance(result.get("requires_approval"), bool)
    ):
        raise OPAError("OPA decision is malformed")
    return Decision(allow=result["allow"], requires_approval=result["requires_approval"])


def _sha256_files(paths) -> str:
    digest = hashlib.sha256()
    for path in sorted(paths):
        digest.update(str(Path(path).name).encode())
        digest.update(Path(path).read_bytes())
    return digest.hexdigest()


def policy_revisions(policy_root: Path, product_policy_files: dict) -> dict:
    """Content hashes of the platform guardrails and each product's domain policy.

    Changing any rule changes the revision, so an audit record names the exact rules that decided it.
    """
    root = Path(policy_root)
    platform_files = [
        path for path in (root / "platform/governance/opa-policies").glob("*.rego")
        if not path.name.endswith("_test.rego")
    ]
    return {
        "platform": _sha256_files(platform_files),
        "domains": {
            product_id: _sha256_files([path]) if path.exists() else "missing"
            for product_id, path in product_policy_files.items()
        },
    }


def verified_policy_revisions(files: dict, product_policy_paths: dict) -> dict:
    """The policy revisions computed from the verified bundle's bytes, with the same hashing as `policy_revisions`.

    `files` maps bundle paths (guardrails/<name>.rego, domains/<domain>/policy/<name>.rego) to bytes. Each audit record
    names the rules OPA actually evaluated, which are these bytes (fabric G1b).
    """
    def digest(named) -> str:
        h = hashlib.sha256()
        for name, data in sorted(named):
            h.update(name.encode())
            h.update(data)
        return h.hexdigest()

    platform = [(Path(path).name, data) for path, data in files.items()
                if path.startswith("guardrails/") and not path.endswith("_test.rego")]
    domains = {}
    for product_id, path in product_policy_paths.items():
        data = files.get(path)
        domains[product_id] = digest([(Path(path).name, data)]) if data is not None else "missing"
    return {"platform": digest(platform), "domains": domains}


WRITE_OUTCOMES = ("direct", "requires_owner_review", "requires_subject_consent", "forbidden", "refused_pii")


async def decide_write_outcome(
    policy_input: dict,
    *,
    url: Optional[str] = None,
    transport: Optional[httpx.AsyncBaseTransport] = None,
) -> str:
    """The outcome of a write (addendum W2): direct, requires_owner_review, forbidden or refused_pii. Anything else from
    OPA is an error, never a default, so an unreadable policy refuses the write."""
    url = url or os.getenv("OPA_WRITE_URL", DEFAULT_OPA_WRITE_URL)
    try:
        async with httpx.AsyncClient(timeout=2.0, transport=transport) as client:
            response = await client.post(url, json={"input": policy_input}, headers=decision_headers())
    except httpx.HTTPError as exc:
        raise OPAError(f"OPA unreachable: {exc}") from exc
    if response.status_code != 200:
        raise OPAError(f"OPA returned HTTP {response.status_code}")
    try:
        result = response.json()["result"]
    except (ValueError, KeyError, TypeError) as exc:
        raise OPAError("OPA response has no result") from exc
    if result not in WRITE_OUTCOMES:
        raise OPAError("OPA write outcome is malformed")
    return result
