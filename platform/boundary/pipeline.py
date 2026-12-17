"""The read path. Every step fails closed: no verified caller, no decision, no grant, no audit means no data."""

import hashlib
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from typing import Awaitable, Callable, Dict, List, Optional

from governance.enforce import mask_rows
from governance.enforce import opa_decide_strategy
from shared.compliance.masking import ColumnMaskingPolicy
from shared.governance.grants import Grant, GrantStore
from shared.governance.products import CLASSIFICATION_ORDER, column_classifications, product_policy_input
from shared.identity import Caller

from .ledger import ReadLedger
from .policy import Decision, OpaUrls
from .reader import FixtureReader
from .sparql import (PII_PREDICATE_NAMES, QueryParseError, ReadOnlyViolation, forward_read,
                     parse_read_only, pattern_predicates, projected_predicates)


class Denied(Exception):
    """The read is refused. status is the HTTP status to return; no data is included."""

    def __init__(self, status: int, detail: str):
        super().__init__(detail)
        self.status = status
        self.detail = detail


@dataclass
class Services:
    products: Dict[str, dict]
    reader: FixtureReader
    grants: GrantStore
    decide: Callable[[dict], Awaitable[Decision]]
    audit: Callable[[dict], Awaitable[None]]
    lineage_check: Callable[[str, bytes], bool]
    revisions: dict
    clock: Callable[[], datetime]
    sparql_endpoints: Dict[str, str] = field(default_factory=dict)
    sparql_transport: object = None
    ledger: ReadLedger = field(default_factory=ReadLedger)
    opa: OpaUrls = field(default_factory=OpaUrls.from_env)


def _base_input(caller: Caller, product: dict, action: str, columns: Optional[List[str]] = None,
                purpose: Optional[str] = None) -> dict:
    """The policy input. For a delegated call, `workload` is the agent and `principal` is the person it acts for.

    The delegation block and the requested columns are present only for delegated calls, so a person's own
    requests keep exactly the input they had before delegation existed.
    """
    policy_input = {
        "action": action,
        "principal": {
            "subject": caller.principal.subject,
            "roles": sorted(caller.principal.roles),
            "owns": sorted(caller.principal.claims.get("owns", [])),
        },
        "workload": {"spiffe_id": caller.spiffe_id},
        "product": product,
    }
    if caller.delegation is not None:
        policy_input["delegation"] = {"actor": caller.delegation.actor, "chain": list(caller.delegation.chain)}
        policy_input["columns"] = list(columns or [])
    if purpose:
        # The masking decision may depend on why the data is read (a KYC grant sees more of a personal value).
        policy_input["purpose"] = purpose
    return policy_input


def delegation_audit(caller: Caller) -> dict:
    """The audit fields that name the delegation. Empty for a person's own request."""
    if caller.delegation is None:
        return {}
    return {"on_behalf_of": caller.principal.subject, "actor_chain": list(caller.delegation.chain)}


async def _deny(services: Services, caller: Caller, product_id: str, columns: List[str],
                purpose: str, reason: str, status: int, extra: Optional[dict] = None) -> Denied:
    """Audit the refusal. If the audit write fails, the refusal still stands."""
    try:
        await services.audit({
            **(extra or {}),
            "timestamp": services.clock().isoformat(),
            "decision": "deny",
            "reason": reason,
            "subject": caller.principal.subject,
            "roles": sorted(caller.principal.roles),
            "workload_spiffe_id": caller.spiffe_id,
            "product": product_id,
            "columns": columns,
            "purpose": purpose,
            "policy_revisions": services.revisions,
            **delegation_audit(caller),
        })
    except Exception:
        pass
    return Denied(status, reason)


async def authorize(services: Services, caller: Caller, product_id: str, action: str,
                    columns: List[str], purpose: str,
                    lineage_verified: Optional[bool] = None,
                    audit_extra: Optional[dict] = None,
                    extra_input: Optional[dict] = None) -> tuple:
    """Return (product, grant or None). Raises Denied for a refusal and OPAError/other errors for a broken dependency.

    lineage_verified is the snapshot's provenance result for a row read. It is left out for SPARQL, which has no
    single snapshot, so a product that requires provenance is refused on that path.
    """
    product = services.products.get(product_id)
    if product is None:
        raise Denied(404, "product not found")

    policy_input = _base_input(caller, product_policy_input(product), action, columns)
    if extra_input:
        policy_input.update(extra_input)
    if lineage_verified is not None:
        policy_input["lineage_verified"] = lineage_verified
    decision = await services.decide(policy_input)
    if not decision.allow:
        if product.get("access_policy", {}).get("require_provenance") and lineage_verified is not True:
            reason = ("provenance required: lineage did not verify" if lineage_verified is False
                      else "provenance required: this path has no verified snapshot")
        else:
            reason = "policy denies this read"
        raise await _deny(services, caller, product_id, columns, purpose, reason, 403, audit_extra)

    grant: Optional[Grant] = None
    if decision.requires_approval:
        grant = services.grants.find_valid(
            subject=caller.principal.subject,
            workload_spiffe_id=caller.spiffe_id,
            product_id=product_id,
            columns=columns,
            purpose=purpose,
            now=services.clock(),
        )
        if grant is None:
            raise await _deny(services, caller, product_id, columns, purpose,
                              "approval required: no valid grant", 403, audit_extra)
    return product, grant


def _policy_for(product: dict, product_id: str) -> ColumnMaskingPolicy:
    policy = ColumnMaskingPolicy()
    for column, classification in column_classifications(product).items():
        policy.add_policy(product_id, column, classification)
    return policy


def _strategy_decider(base_input: dict, url: str):
    async def decide_strategy(column: str, classification: Optional[str]) -> str:
        return await opa_decide_strategy({
            **base_input,
            "column": column,
            "column_classification": classification,
        }, url=url)
    return decide_strategy


async def read_rows(services: Services, caller: Caller, product_id: str,
                    columns: List[str], purpose: str) -> dict:
    if not columns:
        raise Denied(400, "columns is required")
    try:
        known = set(services.reader.columns(product_id))
    except LookupError as exc:
        raise Denied(404, "no data for product") from exc
    unknown = [c for c in columns if c not in known]
    if unknown:
        raise Denied(400, f"unknown columns: {', '.join(unknown)}")

    # Provenance is checked before the decision, so the guardrail can require it.
    snapshot = services.reader.snapshot(product_id)
    snapshot_sha256 = hashlib.sha256(snapshot).hexdigest()
    lineage_verified = services.lineage_check(product_id, snapshot)

    product, grant = await authorize(services, caller, product_id, "read", columns, purpose,
                                     lineage_verified=lineage_verified)
    rows = services.reader.read(product_id, columns)

    base = _base_input(caller, product_policy_input(product), "read", columns, purpose)
    masked = await mask_rows(
        rows,
        product_id,
        columns,
        user_id=caller.principal.subject,
        user_role=",".join(sorted(caller.principal.roles)) or "none",
        policy=_policy_for(product, product_id),
        decide_strategy=_strategy_decider(base, services.opa.masking),
        write_audit=services.audit,
        extra_audit={
            "action": "read",
            "decision": "allow",
            "subject": caller.principal.subject,
            "roles": sorted(caller.principal.roles),
            "workload_spiffe_id": caller.spiffe_id,
            "product": product_id,
            "purpose": purpose,
            "grant_id": grant.id if grant else None,
            "lineage_verified": lineage_verified,
            "snapshot_sha256": snapshot_sha256,
            "policy_revisions": services.revisions,
            "timestamp": services.clock().isoformat(),
            **delegation_audit(caller),
        },
    )
    return {"product_id": product_id, "columns": columns, "rows": masked,
            "lineage_verified": lineage_verified, "grant_id": grant.id if grant else None,
            "snapshot_sha256": snapshot_sha256}


DEFAULT_MIN_GROUP = 5


async def read_aggregate(services: Services, caller: Caller, product_id: str, group_by: str,
                         purpose: str) -> dict:
    """Counts per value of one public column. Groups below the product's minimum size are suppressed, and the
    number of suppressed groups is reported, never their values. No row leaves the boundary."""
    product = services.products.get(product_id)
    if product is None:
        raise Denied(404, "product not found")
    try:
        known = set(services.reader.columns(product_id))
    except LookupError as exc:
        raise Denied(404, "no data for product") from exc
    if group_by not in known:
        raise Denied(400, f"unknown column: {group_by}")
    if column_classifications(product).get(group_by) != "public":
        raise Denied(403, "counts may only be grouped by a public column")

    product, grant = await authorize(services, caller, product_id, "aggregate", [group_by], purpose)
    minimum = int(product.get("access_policy", {}).get("aggregate_min_group", DEFAULT_MIN_GROUP))
    counts = Counter(str(row[group_by]) for row in services.reader.read(product_id, [group_by]))
    snapshot_sha256 = hashlib.sha256(services.reader.snapshot(product_id)).hexdigest()
    groups = [{"value": value, "count": count} for value, count in sorted(counts.items()) if count >= minimum]
    suppressed = sum(1 for count in counts.values() if count < minimum)
    await services.audit({
        "action": "aggregate",
        "decision": "allow",
        "subject": caller.principal.subject,
        "roles": sorted(caller.principal.roles),
        "workload_spiffe_id": caller.spiffe_id,
        "product": product_id,
        "purpose": purpose,
        "group_by": group_by,
        "min_group_size": minimum,
        "suppressed_groups": suppressed,
        "snapshot_sha256": snapshot_sha256,
        "grant_id": grant.id if grant else None,
        "policy_revisions": services.revisions,
        "timestamp": services.clock().isoformat(),
        **delegation_audit(caller),
    })
    return {"product_id": product_id, "group_by": group_by, "groups": groups,
            "suppressed_groups": suppressed, "min_group_size": minimum,
            "grant_id": grant.id if grant else None}


def predicate_classes(product: dict) -> Dict[str, str]:
    """Predicate local name -> classification, for the predicates this product's SPARQL may read.

    A product column maps to its camelCase predicate (fraud_score -> fraudScore). The PII predicates
    are always pii, whichever product they appear in.
    """
    classes = {_camel(column): cls for column, cls in column_classifications(product).items()}
    classes.update({name: "pii" for name in PII_PREDICATE_NAMES})
    return classes


def _camel(column: str) -> str:
    head, *rest = column.split("_")
    return head + "".join(part.capitalize() for part in rest)


def _strictest(classes: List[str]) -> str:
    return max(classes, key=CLASSIFICATION_ORDER.index)


async def read_sparql(services: Services, caller: Caller, product_id: str,
                      query: str, purpose: str) -> dict:
    product = services.products.get(product_id)
    if product is None:
        raise Denied(404, "product not found")
    endpoint = services.sparql_endpoints.get(product["domain"])
    if endpoint is None:
        raise Denied(404, "no SPARQL endpoint for this domain")

    try:
        algebra = parse_read_only(query)
        origins = projected_predicates(algebra)
    except (ReadOnlyViolation, QueryParseError) as exc:
        raise Denied(400, str(exc)) from exc

    # Every predicate the query tests is checked, not only the projected ones (R6): a constant object or a
    # FILTER on a predicate that is not projected reveals data just as a projection does.
    known = predicate_classes(product)
    needed = sorted(pattern_predicates(algebra))
    unknown = [p for p in needed if p not in known]
    if unknown:
        raise Denied(400, f"predicates outside this product's contract: {', '.join(unknown)}")

    # Grants are checked against the predicates the query reads, so a grant for one predicate
    # does not open another, and an alias cannot change what is read.
    query_hash = {"query_sha256": hashlib.sha256(query.encode()).hexdigest(), "channel": "sparql"}
    product, grant = await authorize(services, caller, product_id, "read", needed, purpose,
                                     audit_extra=query_hash)

    results = await forward_read(endpoint, query, transport=services.sparql_transport)
    variables = [v for v in origins if v in results.get("head", {}).get("vars", [])]
    policy = ColumnMaskingPolicy()
    for variable in variables:
        policy.add_policy(product_id, variable,
                          _strictest([known[p] for p in origins[variable]]))

    raw = results.get("results", {}).get("bindings", [])
    rows = [{v: binding[v]["value"] for v in variables if v in binding} for binding in raw]

    base = _base_input(caller, product_policy_input(product), "read", needed)
    masked_rows = await mask_rows(
        rows,
        product_id,
        variables,
        user_id=caller.principal.subject,
        user_role=",".join(sorted(caller.principal.roles)) or "none",
        policy=policy,
        decide_strategy=_strategy_decider(base, services.opa.masking),
        write_audit=services.audit,
        extra_audit={
            "action": "read",
            "decision": "allow",
            **query_hash,
            **delegation_audit(caller),
            "subject": caller.principal.subject,
            "roles": sorted(caller.principal.roles),
            "workload_spiffe_id": caller.spiffe_id,
            "product": product_id,
            "purpose": purpose,
            "predicates": needed,
            "grant_id": grant.id if grant else None,
            "lineage_verified": False,
            "policy_revisions": services.revisions,
            "timestamp": services.clock().isoformat(),
        },
    )

    bindings = []
    for source, masked in zip(raw, masked_rows):
        bindings.append({
            v: {"type": source[v]["type"], "value": masked.get(v)}
            for v in variables if v in source
        })
    return {"head": {"vars": variables}, "results": {"bindings": bindings},
            "grant_id": grant.id if grant else None}
