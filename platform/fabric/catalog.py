"""The fabric's catalog (fabric F6): what products exist, who owns them, what they contain, and which boundary to ask.

The catalog is part of the signed governance bundle (`catalog/products.json`), built from the data-product YAML. Agents
discover through it. The fabric never serves rows and never proxies a data call: a discovery answer says which boundary
owns a product and the path to ask, and the agent calls that boundary with its own delegated token.

Two kinds of field, kept apart in code:
- ROUTE_FIELDS: signed, owner-authored. Routing and access questions read only these.
- Inferred metadata (popularity, anything a system computes): ranks search results and nothing else. `search` takes it
  as a separate argument; `route_for` does not accept it.
"""

from pathlib import Path
from typing import Dict, Iterable, List, Optional

import yaml

# The answer to "which boundary, how, and under what signed facts". Nothing here is inferred.
ROUTE_OUTPUT = ("id", "boundary", "gateway", "read_path", "purpose_required", "access", "write", "classifications")
GATEWAY = "https://gateway:8443"


def _product_entry(product: dict) -> dict:
    policy = product.get("access_policy", {})
    return {
        "id": f"{product['domain']}.{product['name']}" if "." not in product["name"] else product["name"],
        "name": product["name"],
        "domain": product["domain"],
        "owner": product.get("owner"),
        "description": " ".join(str(product.get("description", "")).split()),
        "tags": sorted(product.get("tags", [])),
        "route": {
            "boundary": f"boundary-{product['domain']}",
            "gateway": GATEWAY,
            "read_path": f"/products/{product['domain']}.{product['name']}/rows",
            "purpose_required": True,
        },
        "access": {
            "default": policy.get("default", "deny"),
            "approval_required": bool(policy.get("approval_required", True)),
            "approval_sla_hours": policy.get("approval_sla_hours"),
            "agents": "delegated read with a grant; the owning boundary decides",
        },
        "write": {
            "kind": product.get("write_kind"),
            "mode": product.get("write_mode"),
            "subject_consent": bool(product.get("subject_consent", False)),
        },
        "classifications": {c["name"]: c.get("classification") for c in policy.get("columns", [])},
    }


def build_catalog(repo: Path) -> dict:
    """The catalog document, from every data-product YAML under domains/."""
    products: Dict[str, dict] = {}
    for path in sorted(Path(repo, "domains").glob("*/data-products/*.yaml")):
        entry = _product_entry(yaml.safe_load(path.read_text()))
        products[entry["id"]] = entry
    return {"products": products}


class CatalogError(Exception):
    """The catalog states an access or write fact that the domain's signed contract does not."""


def check_against_contracts(catalog: dict, contracts_by_domain: Dict[str, dict]) -> None:
    """Every entry's access and write facts must equal its domain's signed contract (contracts.json, domain-signed).

    So the fabric's signature on the catalog cannot introduce an access or write claim that the domain did not sign.
    """
    for entry in catalog["products"].values():
        contract = contracts_by_domain.get(entry["domain"], {}).get("products", {}).get(entry["name"])
        if contract is None:
            raise CatalogError(f"{entry['id']}: no signed contract for this product")
        policy = contract.get("access_policy") or {}
        claimed = (entry["write"]["kind"], entry["write"]["subject_consent"], entry["access"]["default"],
                   entry["access"]["approval_required"])
        signed = (contract.get("write_kind"), bool(contract.get("subject_consent", False)),
                  policy.get("default", "deny"), bool(policy.get("approval_required", True)))
        if claimed != signed:
            raise CatalogError(f"{entry['id']}: the catalog's access or write facts differ from the signed contract")


def route_for(entry: dict) -> dict:
    """Which boundary to ask and how. Reads only the signed fields; inferred metadata is not a parameter."""
    route = entry["route"]
    return {
        "id": entry["id"],
        "boundary": route["boundary"],
        "gateway": route["gateway"],
        "read_path": route["read_path"],
        "purpose_required": route["purpose_required"],
        "access": entry["access"],
        "write": entry["write"],
        "classifications": entry["classifications"],
    }


def search(catalog: dict, *, query: Optional[str] = None, domain: Optional[str] = None,
           inferred: Optional[Dict[str, float]] = None) -> List[dict]:
    """Matching entries. `inferred` (product id -> score) orders the results and never filters or routes them."""
    results: Iterable[dict] = catalog["products"].values()
    if domain:
        results = [p for p in results if p["domain"] == domain]
    if query:
        needle = query.lower()
        results = [p for p in results
                   if needle in " ".join([p["name"], p["domain"], *p["tags"]]).lower()]
    scores = inferred or {}
    return sorted(results, key=lambda p: (-scores.get(p["id"], 0.0), p["id"]))
