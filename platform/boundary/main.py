"""Boundary HTTP service. Only the gateway reaches it; the gateway verifies the client certificate.

Run: uvicorn --factory boundary.main:get_app --app-dir platform
"""

import json
import os
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import List, Optional

import httpx
from fastapi import Depends, FastAPI, HTTPException, Query, Request
from pydantic import BaseModel

from governance.enforce import OPAError as MaskingOPAError
from governance.enforce import elasticsearch_write_audit
from shared.governance.grants import GrantStore, MemoryGrantStore, PostgresGrantStore, utc_now
from shared.identity.spiffe import boundary_signer, boundary_spiffe_id
from shared.governance.products import load_products
from shared.identity import AuthError, Caller, CallerVerifier, JWKSCache
from shared.identity import Principal
from delegation import DelegationError, GatewayTrust, JtiCache, load_gateway_trusts, verify_forwarded
from proposals.payload import PayloadError
from proposals.writer import GovernedWriter, ProposalConflict, ProposalNotFound
from fabric.core import identity_params
from fabric.gate import FabricGate, max_staleness_from_env, pull_interval_from_env
from fabric.outbox import Outbox

from . import consent
from . import direct_writes
from . import writes as write_contracts

from . import proposals as governed
from .ledger import ReadLedger
from .lineage_check import make_lineage_check
from .pipeline import Denied, Services, read_aggregate, read_rows, read_sparql
from .opa_policy import OpaPolicySync
from .policy import OPAError, OpaUrls, decide, policy_revisions, verified_policy_revisions
from .reader import FixtureReader
from .sparql import UpstreamError

REPO_ROOT = Path(__file__).resolve().parents[2]
LOOPBACK_HOST = "127.0.0.1"
NOT_SERVED = "this boundary does not serve this product"
PRODUCT_WITH_PROPOSALS = "risk-compliance.risk-review-notes"


@dataclass(frozen=True)
class Settings:
    domain: str  # the one domain this boundary serves; every other product is refused
    domains_dir: Path
    fixtures_dir: Path
    lineage_dir: Path
    lineage_trust_dir: Path
    policy_root: Path
    idp_jwks_url: str
    idp_issuer: str
    idp_audience: str
    fuseki_endpoints: dict
    grant_store: str
    delegation_trust_dir: Path
    proposal_state_dir: Path
    writer_key_path: Path
    boundary_spiffe_id: str
    loopback_port: int
    opa: OpaUrls = field(default_factory=OpaUrls.from_env)
    # The governance bundle this boundary admits at startup (fabric F4). None only in tests that build the app directly;
    # the container entrypoint (get_app) refuses to start without it.
    fabric: Optional["FabricPaths"] = None
    # Where this boundary ships every audit record it writes (fabric F5): one hash-chained JSONL file for the domain.
    outbox_dir: Optional[Path] = None

    @classmethod
    def from_env(cls) -> "Settings":
        domain = os.environ["DOMAIN"]
        return cls(
            domain=domain,
            domains_dir=Path(os.getenv("DOMAINS_DIR", REPO_ROOT / "domains")),
            fixtures_dir=Path(os.getenv("FIXTURES_DIR", REPO_ROOT / "platform/boundary/fixtures")),
            lineage_dir=Path(os.getenv("LINEAGE_DIR", REPO_ROOT / "platform/lineage/attestations")),
            lineage_trust_dir=Path(os.getenv("LINEAGE_TRUST_DIR", REPO_ROOT / "platform/lineage/trust-config")),
            policy_root=Path(os.getenv("POLICY_ROOT", REPO_ROOT)),
            idp_jwks_url=os.getenv("IDP_JWKS_URL", "http://dev-idp:8090/.well-known/jwks.json"),
            idp_issuer=os.getenv("IDP_ISSUER", "http://dev-idp:8090"),
            idp_audience=os.getenv("IDP_AUDIENCE", "data-mesh"),
            fuseki_endpoints=json.loads(os.getenv(
                "FUSEKI_ENDPOINTS",
                '{"risk-compliance": "http://risk-compliance-fuseki:3030/risk_compliance/sparql"}',
            )),
            grant_store=os.getenv("GRANT_STORE", "postgres"),
            delegation_trust_dir=Path(os.getenv("DELEGATION_TRUST_DIR", REPO_ROOT / "platform/delegation/trust-config")),
            proposal_state_dir=Path(os.getenv("PROPOSAL_STATE_DIR", REPO_ROOT / "platform/proposals/state")),
            writer_key_path=Path(os.getenv(
                "PROPOSAL_SIGNING_KEY", REPO_ROOT / "platform/lineage/keys" / f"{boundary_signer(domain)[0]}.key")),
            boundary_spiffe_id=os.getenv("BOUNDARY_SPIFFE_ID", boundary_spiffe_id(domain)),
            loopback_port=int(os.getenv("LOOPBACK_PORT", "8080")),
            opa=OpaUrls.from_env(),
            fabric=FabricPaths.from_env(),
            outbox_dir=Path(os.environ["FABRIC_OUTBOX_DIR"]) if os.getenv("FABRIC_OUTBOX_DIR") else None,
        )


@dataclass(frozen=True)
class FabricPaths:
    bundle_dir: Path
    anchors_dir: Path
    state_dir: Path
    status_dir: Optional[Path] = None  # shared by the boundaries; the fabric's drift report reads it (F4-5)
    pull_interval_seconds: float = 60.0
    max_staleness_seconds: Optional[float] = None  # off unless set (F4-3)

    @classmethod
    def from_env(cls) -> Optional["FabricPaths"]:
        bundle = os.getenv("FABRIC_BUNDLE_DIR")
        if not bundle:
            return None
        status = os.getenv("FABRIC_STATUS_DIR")
        return cls(
            bundle_dir=Path(bundle),
            anchors_dir=Path(os.getenv("FABRIC_ANCHORS_DIR", "/fabric/anchors")),
            state_dir=Path(os.getenv("FABRIC_STATE_DIR", "/state/fabric")),
            status_dir=Path(status) if status else None,
            pull_interval_seconds=pull_interval_from_env(),
            max_staleness_seconds=max_staleness_from_env(),
        )


class ReadBody(BaseModel):
    query: str


class ProposalBody(BaseModel):
    format: str = "turtle"
    payload: str
    derived_from: List[str] = []


class DecisionBody(BaseModel):
    reason: str = ""


class WriteBody(BaseModel):
    rows: List[dict]
    derived_from: List[str] = []
    kind: Optional[str] = None  # captured | derived; defaults to the product's kind


def build_writer(settings: Settings, clock, *, product_id: str = PRODUCT_WITH_PROPOSALS) -> Optional[GovernedWriter]:
    """The governed writer for the review-notes product, or None when its signing key is not provisioned."""
    if not settings.writer_key_path.exists():
        return None
    keyid, producer = boundary_signer(settings.domain)
    return GovernedWriter(
        product_id=product_id,
        snapshot_dir=settings.fixtures_dir,
        attestation_dir=settings.lineage_dir,
        history_dir=settings.proposal_state_dir / "history",
        private_key_pem=settings.writer_key_path.read_bytes(),
        keyid=keyid,
        producer_spiffe_id=producer,
        clock=clock,
    )


def build_direct_writers(settings: Settings, clock, products: dict) -> dict:
    """A governed writer for each product that takes direct writes (addendum W1). Each one's current snapshot is kept
    in the state directory, never in the tracked fixtures, and starts from the product's fixture (empty for the new
    products). The review-notes writer is built by build_writer, since its snapshot is the tracked fixture."""
    if not settings.writer_key_path.exists():
        return {}
    writers = {}
    keyid, producer = boundary_signer(settings.domain)
    for product_id, product in products.items():
        if "write_kind" not in product or product_id == PRODUCT_WITH_PROPOSALS:
            continue
        fixture = settings.fixtures_dir / f"{product_id}.json"
        if not fixture.exists():
            continue
        columns = json.loads(fixture.read_text())["columns"]
        writers[product_id] = GovernedWriter(
            product_id=product_id,
            snapshot_dir=settings.proposal_state_dir / "products",
            attestation_dir=settings.lineage_dir,
            history_dir=settings.proposal_state_dir / "history",
            private_key_pem=settings.writer_key_path.read_bytes(),
            keyid=keyid,
            producer_spiffe_id=producer,
            clock=clock,
            columns=columns,
            seed_dir=settings.fixtures_dir,
        )
    return writers


def stamp_revisions(record: dict, base_revisions: dict, admitted, verified_policy=None, product_paths=None) -> dict:
    """Every audit record names the bundle revision this boundary runs (fabric F4), read once here, and the domain
    policy revision that decided it. The bundle identity is read at write time, so it is the bundle that enforced.
    With the verified policy bytes, the policy revisions are the ones OPA evaluated (fabric G1b)."""
    revisions = dict(record.get("policy_revisions") or base_revisions)
    if verified_policy is not None and product_paths is not None:
        revisions.update(verified_policy_revisions(verified_policy, product_paths))
    if admitted is not None:
        revisions["fabric_bundle"] = admitted.identity()
    return {**record, "policy_revisions": revisions}


def create_app(settings: Settings, *, grants: Optional[GrantStore] = None,
               decide_fn=None, audit=elasticsearch_write_audit,
               clock=utc_now, sparql_transport=None, jwks_fetch=None,
               gateway_trusts: Optional[List[GatewayTrust]] = None, writer: Optional[GovernedWriter] = None,
               writers: Optional[dict] = None, limits: Optional[governed.Limits] = None,
               policy_sync=None) -> FastAPI:
    # One boundary, one domain: the products of every other domain are not loaded here at all.
    products = {pid: p for pid, p in load_products(settings.domains_dir).items() if p["domain"] == settings.domain}
    gate = None
    if settings.fabric is not None:
        gate = FabricGate(bundle_dir=settings.fabric.bundle_dir, anchors_dir=settings.fabric.anchors_dir,
                          state_dir=settings.fabric.state_dir, domain=settings.domain,
                          policy_root=settings.policy_root, status_dir=settings.fabric.status_dir,
                          trust_dir=settings.lineage_trust_dir, delegation_dir=settings.delegation_trust_dir,
                          expected_identity=identity_params(settings.idp_issuer, settings.idp_audience),
                          max_staleness_seconds=settings.fabric.max_staleness_seconds,
                          # OPA loads the verified policy from the bundle and must confirm it (fabric G1b). Tests may
                          # pass their own sync; the default is this boundary's loopback OPA.
                          policy_sync=policy_sync or OpaPolicySync(os.getenv("OPA_BASE_URL", "http://127.0.0.1:8181")))
        gate.admit()  # raises BundleRefused: the boundary does not start with a bundle it cannot verify
    outbox = Outbox(settings.outbox_dir, settings.domain) if settings.outbox_dir is not None else None
    product_policy_paths = {pid: f"domains/{p['domain']}/policy/{p['name']}.rego" for pid, p in products.items()}
    if decide_fn is None:
        decide_fn = partial(decide, url=settings.opa.decision)
    if gateway_trusts is None:
        gateways_file = settings.delegation_trust_dir / "gateways.json"
        gateway_trusts = load_gateway_trusts(gateways_file) if gateways_file.exists() else []
    jti_cache = JtiCache()
    if writer is None and PRODUCT_WITH_PROPOSALS in products:
        writer = build_writer(settings, clock)
    writers = dict(writers or {})
    if writer is not None:
        writers[writer.product_id] = writer
    for product_id, direct in build_direct_writers(settings, clock, products).items():
        writers.setdefault(product_id, direct)
    limits = limits or governed.Limits()
    ledger = ReadLedger()
    if grants is None:
        if settings.grant_store == "memory":
            grants = MemoryGrantStore()  # development only: grants do not survive a restart
        else:
            grants = PostgresGrantStore()

    async def audited(record: dict) -> None:
        # The boundary's own ledger learns a read only after its audit record is durably written, and the outbox
        # gets the same record after the audit store has it (fabric F5).
        record = stamp_revisions(record, services.revisions, gate.admitted if gate is not None else None,
                                 verified_policy=gate.active_policy() if gate is not None else None,
                                 product_paths=product_policy_paths)
        await audit(record)
        if outbox is not None:
            outbox.append(record)
        ledger.observe(record)

    services = Services(
        products=products,
        reader=FixtureReader(settings.fixtures_dir, settings.proposal_state_dir / "products"),
        grants=grants,
        decide=decide_fn,
        audit=audited,
        lineage_check=make_lineage_check(settings.lineage_dir, settings.lineage_trust_dir),
        revisions=policy_revisions(
            settings.policy_root,
            {pid: settings.policy_root / "domains" / p["domain"] / "policy" / f"{p['name']}.rego"
             for pid, p in products.items()},
        ),
        clock=clock,
        sparql_endpoints=settings.fuseki_endpoints,
        sparql_transport=sparql_transport,
        ledger=ledger,
        opa=settings.opa,
    )
    cache_args = {"fetch": jwks_fetch} if jwks_fetch is not None else {}
    verifier = CallerVerifier(
        jwks=JWKSCache(settings.idp_jwks_url, **cache_args),
        issuer=settings.idp_issuer,
        audience=settings.idp_audience,
    )

    app = FastAPI(title="Data Boundary", version="1.0.0")
    app.state.services = services
    app.state.verifier = verifier
    app.state.fabric_gate = gate
    app.state.fabric_pull_interval = settings.fabric.pull_interval_seconds if settings.fabric else None

    def require_fresh() -> None:
        # Fail closed (F4-3): with a max staleness set and the last confirmed bundle older than it, no data is read.
        # This dependency runs before authentication, so a stale boundary answers the same way to every caller.
        if gate is not None and gate.is_stale(clock()):
            raise HTTPException(status_code=503, detail="governance bundle is stale: the fabric has not confirmed it "
                                                        "within the limit; no data returned")
        # Fail closed (G1b): the policy OPA evaluates must be the verified bundle's. Until OPA confirms it, no data.
        if gate is not None and not gate.policy_confirmed:
            raise HTTPException(status_code=503, detail="the policy engine does not serve the verified policy; "
                                                        "no data returned")

    def _on_loopback(request: Request) -> bool:
        server = request.scope.get("server")
        return bool(server) and server[0] == LOOPBACK_HOST and server[1] == settings.loopback_port

    def _forwarded_caller(request: Request) -> Caller:
        """A delegated call from the boundary's own sidecar, on the loopback listener only."""
        token = request.headers.get("x-zt-verified-token", "")
        if not token:
            raise HTTPException(status_code=401, detail="no delegated token on the loopback listener")
        try:
            delegation = verify_forwarded(token, gateway_trusts, audience=settings.boundary_spiffe_id,
                                          now=clock(), headers=request.headers)
            jti_cache.record(delegation.token_id, delegation.expires_at, clock())
        except DelegationError as exc:
            raise HTTPException(status_code=401, detail=str(exc)) from exc
        principal = Principal(subject=delegation.user, roles=delegation.roles, claims={})
        return Caller(principal=principal, spiffe_id=delegation.actor, delegation=delegation)

    async def get_caller(request: Request) -> Caller:
        # The two listeners are different kinds of caller. Only the loopback listener, which only the boundary's own
        # sidecar can reach, takes delegated calls. On the mTLS listener the X-ZT-* headers are never read, so a
        # client cannot make a call look delegated by sending them.
        if _on_loopback(request):
            return _forwarded_caller(request)
        try:
            return await verifier.verify(request.headers)
        except AuthError as exc:
            raise HTTPException(status_code=401, detail=str(exc)) from exc
        except httpx.HTTPError as exc:
            raise HTTPException(status_code=503, detail="identity provider unavailable") from exc

    def purpose_or_400(purpose: str) -> str:
        if not purpose:
            raise HTTPException(status_code=400, detail="purpose is required")
        return purpose

    def handle(exc: Exception) -> HTTPException:
        if isinstance(exc, Denied):
            return HTTPException(status_code=exc.status, detail=exc.detail)
        if isinstance(exc, (OPAError, MaskingOPAError, UpstreamError)):
            return HTTPException(status_code=503, detail="dependency unavailable; no data returned")
        return HTTPException(status_code=503, detail="audit or grant store unavailable; no data returned")

    async def _governed(coro):
        try:
            return await coro
        except (Denied, PayloadError) as exc:
            raise HTTPException(status_code=exc.status, detail=exc.detail) from exc
        except ProposalConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ProposalNotFound as exc:
            raise HTTPException(status_code=404, detail="proposal not found") from exc
        except write_contracts.WriteContractError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except write_contracts.WriteConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except Exception as exc:  # any failure leaves the product unchanged and says so
            raise handle(exc) from exc

    def _serves(product_id: str) -> None:
        """A product of another domain is refused here, with the same answer as a product that does not exist."""
        if product_id not in products:
            raise HTTPException(status_code=404, detail=NOT_SERVED)

    def _writer_for(product_id: str) -> GovernedWriter:
        _serves(product_id)
        if writer is None or product_id != writer.product_id:
            raise HTTPException(status_code=404, detail="this product takes no proposals")
        return writer

    def _any_writer_for(product_id: str) -> GovernedWriter:
        _serves(product_id)
        target = writers.get(product_id)
        if target is None:
            raise HTTPException(status_code=404, detail="this product takes no writes")
        return target

    @app.get("/health")
    async def health():
        return {"status": "healthy", "products_loaded": len(products)}

    @app.get("/fabric/status")
    async def fabric_status():
        # What this boundary enforces, and the drift from what the fabric publishes. Internal only: nginx does not
        # route this path.
        if gate is None:
            return {"enforcing": None, "published": None, "drift": ["no governance bundle configured"]}
        return gate.status()

    @app.post("/products/{product_id}/proposals", status_code=201)
    async def post_proposal(product_id: str, body: ProposalBody, caller: Caller = Depends(get_caller)):
        target = _writer_for(product_id)
        return await _governed(governed.propose(services, target, limits, caller, product_id,
                                                body.payload.encode("utf-8"), body.format, body.derived_from))

    @app.get("/products/{product_id}/proposals/{proposal_id}")
    async def get_proposal(product_id: str, proposal_id: str, caller: Caller = Depends(get_caller)):
        target = _writer_for(product_id)
        try:
            record = target.get(proposal_id)
        except ProposalNotFound as exc:
            raise HTTPException(status_code=404, detail="proposal not found") from exc
        owner = caller.delegation is None and "data_owner" in caller.principal.roles
        if caller.principal.subject != record["on_behalf_of"] and not owner:
            raise HTTPException(status_code=403, detail="only the person it acts for, or the owner, may read a proposal")
        return target.view(record)

    @app.post("/products/{product_id}/proposals/{proposal_id}/accept")
    async def accept_proposal(product_id: str, proposal_id: str, caller: Caller = Depends(get_caller)):
        target = _writer_for(product_id)
        return await _governed(governed.decide(services, target, caller, product_id, proposal_id, "accept"))

    @app.post("/products/{product_id}/proposals/{proposal_id}/reject")
    async def reject_proposal(product_id: str, proposal_id: str, body: DecisionBody,
                              caller: Caller = Depends(get_caller)):
        target = _writer_for(product_id)
        return await _governed(governed.decide(services, target, caller, product_id, proposal_id, "reject",
                                               body.reason))

    @app.post("/products/{product_id}/rollback")
    async def rollback_product(product_id: str, body: DecisionBody, caller: Caller = Depends(get_caller)):
        target = _any_writer_for(product_id)
        return await _governed(governed.rollback(services, target, caller, product_id, body.reason))

    @app.post("/products/{product_id}/writes", status_code=201)
    async def post_write(product_id: str, body: WriteBody, caller: Caller = Depends(get_caller)):
        target = _any_writer_for(product_id)
        return await _governed(direct_writes.direct_write(services, target, limits, caller, product_id,
                                                          body.rows, body.derived_from, body.kind))

    # Subject consent (addendum 2, W7): an agent proposes a value the customer decides on; only she accepts or declines.
    @app.post("/products/{product_id}/consent-proposals", status_code=201)
    async def post_consent_proposal(product_id: str, body: WriteBody, caller: Caller = Depends(get_caller)):
        target = _any_writer_for(product_id)
        return await _governed(consent.propose_consent(services, target, limits, caller, product_id,
                                                       body.rows, body.derived_from))

    @app.get("/products/{product_id}/consent-proposals/{proposal_id}")
    async def get_consent_proposal(product_id: str, proposal_id: str, caller: Caller = Depends(get_caller)):
        target = _any_writer_for(product_id)
        try:
            record = target.get(proposal_id)
        except ProposalNotFound as exc:
            raise HTTPException(status_code=404, detail="proposal not found") from exc
        if caller.delegation is not None or consent._subject_of(caller) != record.get("subject"):
            raise HTTPException(status_code=403, detail="only the data subject sees her own consent proposal")
        return consent._view(record)

    @app.post("/products/{product_id}/consent-proposals/{proposal_id}/accept")
    async def accept_consent_proposal(product_id: str, proposal_id: str, caller: Caller = Depends(get_caller)):
        target = _any_writer_for(product_id)
        return await _governed(consent.decide_consent(services, target, caller, product_id, proposal_id, "accept"))

    @app.post("/products/{product_id}/consent-proposals/{proposal_id}/decline")
    async def decline_consent_proposal(product_id: str, proposal_id: str, body: DecisionBody,
                                       caller: Caller = Depends(get_caller)):
        target = _any_writer_for(product_id)
        return await _governed(consent.decide_consent(services, target, caller, product_id, proposal_id, "decline",
                                                      body.reason))

    @app.get("/products/{product_id}/rows")
    async def get_rows(
        product_id: str,
        _fresh: None = Depends(require_fresh),
        caller: Caller = Depends(get_caller),
        columns: str = Query(..., description="comma-separated column names"),
        purpose: str = Query(""),
    ):
        requested = [c for c in columns.split(",") if c]
        _serves(product_id)
        purpose_or_400(purpose)
        try:
            return await read_rows(services, caller, product_id, requested, purpose)
        except Denied as exc:
            raise HTTPException(status_code=exc.status, detail=exc.detail) from exc
        except Exception as exc:  # any failure on the read path denies; never return partial rows
            raise handle(exc) from exc

    @app.get("/products/{product_id}/aggregates")
    async def get_aggregates(
        product_id: str,
        _fresh: None = Depends(require_fresh),
        caller: Caller = Depends(get_caller),
        group_by: str = Query(..., description="one public column"),
        purpose: str = Query(""),
    ):
        _serves(product_id)
        purpose_or_400(purpose)
        try:
            return await read_aggregate(services, caller, product_id, group_by, purpose)
        except Denied as exc:
            raise HTTPException(status_code=exc.status, detail=exc.detail) from exc
        except Exception as exc:
            raise handle(exc) from exc

    @app.post("/products/{product_id}/sparql")
    async def post_sparql(
        product_id: str,
        body: ReadBody,
        _fresh: None = Depends(require_fresh),
        caller: Caller = Depends(get_caller),
        purpose: str = Query(""),
    ):
        _serves(product_id)
        purpose_or_400(purpose)
        try:
            return await read_sparql(services, caller, product_id, body.query, purpose)
        except Denied as exc:
            raise HTTPException(status_code=exc.status, detail=exc.detail) from exc
        except Exception as exc:
            raise handle(exc) from exc

    return app


def create_admin_app(gate: Optional[FabricGate]) -> FastAPI:
    """The admin listener's app (F4-4): status and health only. It serves no data route, so the admin port cannot
    read rows even if it were reached. serve.py binds it to 127.0.0.1 and nothing publishes it."""
    admin = FastAPI(title="Data Boundary admin", version="1.0.0")

    @admin.get("/health")
    async def health():
        return {"status": "healthy"}

    @admin.get("/fabric/status")
    async def fabric_status():
        if gate is None:
            return {"enforcing": None, "published": None, "drift": ["no governance bundle configured"]}
        return gate.status()

    return admin


def get_app() -> FastAPI:
    """Application factory for `uvicorn --factory boundary.main:get_app --app-dir platform`."""
    settings = Settings.from_env()
    if settings.fabric is None:
        # Fail closed: a boundary does not start without a governance bundle to admit (fabric F4).
        raise RuntimeError("FABRIC_BUNDLE_DIR is required: a boundary starts only with a verified governance bundle")
    if settings.outbox_dir is None:
        # Every audit record is shipped to the outbox (fabric F5); a boundary that cannot ship does not start.
        raise RuntimeError("FABRIC_OUTBOX_DIR is required: a boundary ships every audit record to its outbox")
    return create_app(settings)
