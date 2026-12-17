"""The fabric's catalog (fabric F6): what products exist, who owns them, what they contain, and which boundary to ask.

The catalog is part of the signed governance bundle (`catalog/products.json`), built from the data-product YAML. Agents
discover through it. The fabric never serves rows and never proxies a data call: a discovery answer says which boundary
owns a product and the path to ask, and the agent calls that boundary with its own delegated token.

Two kinds of field, kept apart in code:
- Signed facts (`signed_facts`): derived from the domain's signed contract fields (see packages.policy_fields). Access
  and write answers (grant, agents allowed, write tier, classifications) come only from these. `check_against_contracts`
  refuses any catalog entry whose signed facts differ from the domain's signed contract.
- Inferred metadata (popularity, anything a system computes): ranks search results and nothing else. `search` takes it
  as a separate argument; `route_for` does not accept it.

Core terms (`core_terms`) are descriptive, not access: they name the shared core ontology terms a product uses (see
core_terms below).
"""

from functools import lru_cache
from pathlib import Path
from typing import Dict, Iterable, List, Optional

import yaml
from rdflib import OWL, RDF, RDFS, Graph, Namespace, URIRef

from .packages import policy_fields

FINTECH = Namespace("https://chakracommerce.com/ontology/fintech/")
ROUTE_OUTPUT = ("id", "boundary", "gateway", "read_path", "purpose_required", "grant", "agents_allowed", "access",
                "write", "classifications")
GATEWAY = "https://gateway:8443"

CLASSIFICATION_ORDER = ["public", "internal", "sensitive", "confidential", "pii", "restricted"]
# The platform guardrails require a grant to read a product of these classes (guardrails.rego, platform_requires_approval).
GRANT_CLASSES = {"pii", "confidential", "restricted"}
# Core section 3: provenance properties required on every entity, so every product's records carry them.
PROVENANCE_TERMS = ("sourceSystem", "sourceIngestionTime")


class CatalogError(Exception):
    """The catalog states an access or write fact that the domain's signed contract does not."""


def _product_classification(classifications: Dict[str, Optional[str]]) -> str:
    """The highest column class. No columns, or an unknown class, makes the product restricted (fail closed)."""
    levels = list(classifications.values())
    if not levels or any(level not in CLASSIFICATION_ORDER for level in levels):
        return "restricted"
    return max(levels, key=CLASSIFICATION_ORDER.index)


def agent_tier(write_kind: Optional[str], agent_writes: dict) -> str:
    """The most an agent may do to write this product, from the signed write kind and agent_writes.

    none: the product has no write contract. direct: the agent writes the listed columns itself. requires_subject_consent
    or requires_owner_review: the agent may only propose (captured or derived). forbidden: no agent write at all.
    """
    if write_kind not in ("captured", "derived"):
        return "none"
    if agent_writes["direct_columns"]:
        return "direct"
    if agent_writes["propose"]:
        return "requires_subject_consent" if write_kind == "captured" else "requires_owner_review"
    return "forbidden"


def signed_facts(contract_fields: dict) -> dict:
    """Every access and write fact the catalog states, computed from one product's signed contract fields.

    `contract_fields` is the product's entry in contracts.json (or the same fields built from its YAML). The catalog and
    the check against the contract both use this function, so they cannot disagree about what the domain signed.
    """
    access = contract_fields["access_policy"]
    classifications = contract_fields["classifications"]
    approval = bool(access.get("approval_required", True))
    classification = _product_classification(classifications)
    return {
        "default": access.get("default", "deny"),
        "approval_required": approval,
        # A grant is required when the domain asks for approval, or the platform requires one for the class.
        "grant_required": approval or classification in GRANT_CLASSES,
        "grant_columns": sorted(classifications),
        "agents_allowed": bool(contract_fields["allow_agents"]),
        "write_kind": contract_fields["write_kind"],
        "write_mode": contract_fields["write_mode"],
        "subject_consent": bool(contract_fields["subject_consent"]),
        "agent_propose": contract_fields["agent_writes"]["propose"],
        "agent_direct_columns": contract_fields["agent_writes"]["direct_columns"],
        "agent_tier": agent_tier(contract_fields["write_kind"], contract_fields["agent_writes"]),
        "classifications": classifications,
    }


@lru_cache(maxsize=None)
def _graph(path: str) -> Graph:
    return Graph().parse(path, format="turtle")


def _local_names(graph: Graph) -> set:
    """The fintech terms a graph mentions, in any position (class, property, path, or value)."""
    names = set()
    for triple in graph:
        for term in triple:
            if isinstance(term, URIRef) and str(term).startswith(str(FINTECH)):
                names.add(str(term)[len(str(FINTECH)):])
    return names


def core_vocabulary(repo: Path) -> set:
    """The local names of the terms the core ontology defines: classes and properties, not deprecated aliases."""
    graph = _graph(str(Path(repo) / "semantics/core/fintech-core.ttl"))
    defined = set()
    for kind in (RDFS.Class, RDF.Property):
        for subject in graph.subjects(RDF.type, kind):
            if isinstance(subject, URIRef) and str(subject).startswith(str(FINTECH)) \
                    and (subject, RDF.type, OWL.DeprecatedProperty) not in graph:
                defined.add(str(subject)[len(str(FINTECH)):])
    return defined


def core_terms(repo: Path, product: dict) -> List[str]:
    """The shared core terms a product uses, as `fintech:<name>`, sorted. Deterministic, from the shape files.

    A product uses the core terms that appear in the shape files that govern it: semantics/shapes/<domain>-shapes.ttl,
    semantics/shapes/<product>-shapes.ttl when present, and write-products-shapes.ttl for a product with a write
    contract. Only names the core ontology defines are kept (a domain extension term is not a core term). The core's
    provenance terms are added to every product, since the core requires them on every entity. Every product therefore
    has at least one term.
    """
    shapes = Path(repo) / "semantics/shapes"
    files = [shapes / f"{product['domain']}-shapes.ttl", shapes / f"{product['name']}-shapes.ttl"]
    if product.get("write_kind"):
        files.append(shapes / "write-products-shapes.ttl")
    used = set(PROVENANCE_TERMS)
    for path in files:
        if path.exists():
            used |= _local_names(_graph(str(path)))
    return [f"fintech:{name}" for name in sorted(used & core_vocabulary(repo))]


def _product_entry(repo: Path, product: dict) -> dict:
    fields = policy_fields(product)
    facts = signed_facts(fields)
    access = product.get("access_policy") or {}
    return {
        "id": f"{product['domain']}.{product['name']}" if "." not in product["name"] else product["name"],
        "name": product["name"],
        "domain": product["domain"],
        "owner": product.get("owner"),
        "description": " ".join(str(product.get("description", "")).split()),
        "tags": sorted(product.get("tags", [])),
        "core_terms": core_terms(repo, product),
        "route": {
            "boundary": f"boundary-{product['domain']}",
            "gateway": GATEWAY,
            "read_path": f"/products/{product['domain']}.{product['name']}/rows",
            "purpose_required": True,
        },
        "access": {
            "default": facts["default"],
            "approval_required": facts["approval_required"],
            "approval_sla_hours": access.get("approval_sla_hours"),
            "grant_required": facts["grant_required"],
            "grant_scope": {"columns": facts["grant_columns"], "purpose_required": True},
            "agents_allowed": facts["agents_allowed"],
        },
        "write": {
            "kind": facts["write_kind"],
            "mode": facts["write_mode"],
            "subject_consent": facts["subject_consent"],
            "agent_tier": facts["agent_tier"],
            "agent_propose": facts["agent_propose"],
            "agent_direct_columns": facts["agent_direct_columns"],
        },
        "classifications": facts["classifications"],
    }


def build_catalog(repo: Path) -> dict:
    """The catalog document, from every data-product YAML under domains/."""
    products: Dict[str, dict] = {}
    for path in sorted(Path(repo, "domains").glob("*/data-products/*.yaml")):
        entry = _product_entry(Path(repo), yaml.safe_load(path.read_text()))
        products[entry["id"]] = entry
    return {"products": products}


def check_against_contracts(catalog: dict, contracts_by_domain: Dict[str, dict]) -> None:
    """Every entry's signed facts must equal its domain's signed contract (contracts.json, domain-signed).

    Covers access (default, approval, grant), agents allowed, write kind, mode, consent, agent tier and the column
    classifications. So the fabric's signature on the catalog cannot claim more than the domain signed.
    """
    for entry in catalog["products"].values():
        contract = contracts_by_domain.get(entry["domain"], {}).get("products", {}).get(entry["name"])
        if contract is None:
            raise CatalogError(f"{entry['id']}: no signed contract for this product")
        try:
            expected = signed_facts(contract)
        except (KeyError, TypeError) as exc:
            raise CatalogError(f"{entry['id']}: the signed contract lacks a policy field") from exc
        claimed = {
            "default": entry["access"]["default"],
            "approval_required": entry["access"]["approval_required"],
            "grant_required": entry["access"]["grant_required"],
            "grant_columns": entry["access"]["grant_scope"]["columns"],
            "agents_allowed": entry["access"]["agents_allowed"],
            "write_kind": entry["write"]["kind"],
            "write_mode": entry["write"]["mode"],
            "subject_consent": entry["write"]["subject_consent"],
            "agent_propose": entry["write"]["agent_propose"],
            "agent_direct_columns": entry["write"]["agent_direct_columns"],
            "agent_tier": entry["write"]["agent_tier"],
            "classifications": entry["classifications"],
        }
        differing = sorted(key for key in expected if claimed.get(key) != expected[key])
        if differing:
            raise CatalogError(f"{entry['id']}: the catalog's {', '.join(differing)} differ from the signed contract")


def route_for(entry: dict) -> dict:
    """Which boundary to ask, how, and under what signed facts. Reads only the signed fields, never inferred metadata."""
    route = entry["route"]
    access = entry["access"]
    write = entry["write"]
    return {
        "id": entry["id"],
        "boundary": route["boundary"],
        "gateway": route["gateway"],
        "read_path": route["read_path"],
        "purpose_required": route["purpose_required"],
        "grant": {"required": access["grant_required"], "scope": access["grant_scope"]},
        "agents_allowed": access["agents_allowed"],
        "access": {"default": access["default"], "approval_required": access["approval_required"]},
        "write": {
            "kind": write["kind"],
            "mode": write["mode"],
            "subject_consent": write["subject_consent"],
            "agent_tier": write["agent_tier"],
            "agent_propose": write["agent_propose"],
            "agent_direct_columns": write["agent_direct_columns"],
        },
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
