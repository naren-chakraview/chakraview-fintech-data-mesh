"""Discovery's access decisions come from the same OPA decision the owning domain's boundary uses.

Each domain has its own OPA (fabric F1). A product's decision is asked of its own domain's OPA, and a domain with no
configured OPA is refused (fail closed), never decided against another domain's policy.
"""

import json
import os
import sys
from pathlib import Path
from typing import Dict, Optional

import httpx

from shared.governance.products import product_classification, product_policy_input  # noqa: F401
from shared.identity import Caller

# The boundary's OPA client lives in platform/boundary, imported as the `boundary` package.
_PLATFORM = Path(__file__).resolve().parents[2]
if str(_PLATFORM) not in sys.path:
    sys.path.insert(0, str(_PLATFORM))

from boundary.policy import Decision, OPAError, OpaUrls, decide  # noqa: E402

__all__ = ["Decision", "OPAError", "configure_opa", "evaluate_access", "product_classification"]

# DOMAIN_OPA_URLS, for example {"accounts": "http://opa-accounts:8181", ...}, read once at import.
_OPA_BY_DOMAIN: Dict[str, OpaUrls] = {
    domain: OpaUrls.for_base(base)
    for domain, base in json.loads(os.getenv("DOMAIN_OPA_URLS", "{}")).items()
}


def configure_opa(urls: Dict[str, OpaUrls]) -> None:
    """Replace the domain-to-OPA map (the tests and the demos set it; compose sets DOMAIN_OPA_URLS)."""
    _OPA_BY_DOMAIN.clear()
    _OPA_BY_DOMAIN.update(urls)


async def evaluate_access(
    caller: Caller,
    product: dict,
    action: str,
    *,
    transport: Optional[httpx.AsyncBaseTransport] = None,
) -> Decision:
    """Ask the owning domain's OPA for an access decision for a verified caller. Raises OPAError on any failure."""
    urls = _OPA_BY_DOMAIN.get(product["domain"])
    if urls is None:
        raise OPAError(f"no OPA is configured for domain {product['domain']}")
    policy_input = {
        "action": action,
        "principal": {"subject": caller.principal.subject, "roles": sorted(caller.principal.roles)},
        "workload": {"spiffe_id": caller.spiffe_id},
        "product": product_policy_input(product),
    }
    kwargs = {"transport": transport} if transport is not None else {}
    return await decide(policy_input, url=urls.decision, **kwargs)
