"""Discovery through the fabric (fabric F6): the catalog routes agents to the owning boundary, never serves rows, and
inferred metadata never decides routing or access.
"""

import inspect
import json
import sys
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from fastapi.testclient import TestClient

REPO = Path(__file__).resolve().parents[2]
for entry in (REPO, REPO / "platform"):
    if str(entry) not in sys.path:
        sys.path.insert(0, str(entry))

from fabric.bundle import collect, write_bundle  # noqa: E402
from fabric.catalog import (  # noqa: E402
    ROUTE_OUTPUT, CatalogError, build_catalog, check_against_contracts, route_for, search,
)
from fabric.catalog_app import create_catalog_app, get_app, load_verified_catalog  # noqa: E402

KEYS = REPO / "platform/fabric/keys"
DOMAINS = ["accounts", "counterparties", "market-data", "risk-compliance", "transactions"]
RISK = "risk-compliance.risk-scores"


@pytest.fixture(scope="module")
def catalog():
    return build_catalog(REPO)


def test_every_product_routes_to_the_boundary_that_owns_its_domain(catalog):
    assert len(catalog["products"]) == 8
    for product_id, entry in catalog["products"].items():
        assert entry["route"]["boundary"] == f"boundary-{entry['domain']}", product_id
        assert entry["route"]["read_path"] == f"/products/{product_id}/rows", product_id
        assert entry["domain"] in DOMAINS


def test_the_catalog_carries_no_row_values(catalog):
    text = json.dumps(catalog)
    for key in ("rows", "sample", "values", "data", "snapshot"):
        assert f'"{key}"' not in text, key


def test_routing_reads_only_the_signed_route_fields(catalog):
    entry = dict(catalog["products"][RISK], popularity=999, tags=["changed"])

    route = route_for(entry)

    assert set(route) <= set(ROUTE_OUTPUT)
    assert "popularity" not in route


def test_routing_takes_no_inferred_argument():
    assert list(inspect.signature(route_for).parameters) == ["entry"]


def test_inferred_metadata_orders_results_and_never_filters_or_routes(catalog):
    plain = search(catalog)
    ranked = search(catalog, inferred={"transactions.transaction-feed": 0.99, RISK: 0.5})

    assert {p["id"] for p in plain} == {p["id"] for p in ranked}
    assert ranked[0]["id"] == "transactions.transaction-feed"
    for product in ranked:
        assert route_for(product) == route_for(catalog["products"][product["id"]])


def test_a_popular_product_still_routes_to_its_own_boundary(catalog):
    popular = {"accounts.account-master": 1.0}
    assert route_for(catalog["products"]["accounts.account-master"])["boundary"] == "boundary-accounts"
    assert search(catalog, inferred=popular, domain="accounts")[0]["id"] == "accounts.account-master"


def test_the_app_has_no_route_that_reads_rows(catalog):
    app = create_catalog_app(catalog)
    paths = {getattr(r, "path", "") for r in app.routes}

    assert not [p for p in paths if p.endswith("/rows") or "sparql" in p or "aggregates" in p]
    assert paths >= {"/catalog/products", "/catalog/products/{product_id}", "/catalog/products/{product_id}/route"}


def test_the_app_answers_discovery_and_refuses_an_unknown_product(catalog):
    client = TestClient(create_catalog_app(catalog))

    listed = client.get("/catalog/products", params={"domain": "risk-compliance"}).json()
    route = client.get(f"/catalog/products/{RISK}/route").json()

    assert {p["domain"] for p in listed} == {"risk-compliance"}
    assert route["boundary"] == "boundary-risk-compliance"
    assert client.get("/catalog/products/risk-compliance.no-such/route").status_code == 404


def test_every_product_names_core_terms_and_each_one_exists_in_the_core_ontology(catalog):
    from rdflib import OWL, RDF, RDFS, Graph, Namespace, URIRef

    core = Graph().parse(REPO / "semantics/core/fintech-core.ttl", format="turtle")
    ns = Namespace("https://chakracommerce.com/ontology/fintech/")
    defined = {str(s)[len(str(ns)):] for kind in (RDFS.Class, RDF.Property) for s in core.subjects(RDF.type, kind)
               if isinstance(s, URIRef) and (s, RDF.type, OWL.DeprecatedProperty) not in core}
    for product_id, entry in catalog["products"].items():
        assert entry["core_terms"], product_id
        for term in entry["core_terms"]:
            assert term.startswith("fintech:"), term
            assert term[len("fintech:"):] in defined, (product_id, term)


def test_core_terms_follow_the_shape_files_and_the_provenance_rule(catalog):
    assert "fintech:Account" in catalog["products"]["accounts.account-master"]["core_terms"]
    assert "fintech:Transaction" in catalog["products"]["transactions.transaction-feed"]["core_terms"]
    assert "fintech:RiskProfile" not in catalog["products"]["transactions.transaction-feed"]["core_terms"]
    for entry in catalog["products"].values():
        assert {"fintech:sourceSystem", "fintech:sourceIngestionTime"} <= set(entry["core_terms"])


def test_core_terms_never_change_routing(catalog):
    entry = dict(catalog["products"][RISK], core_terms=["fintech:Transaction"])

    assert route_for(entry) == route_for(catalog["products"][RISK])


def test_the_route_answer_states_the_grant_and_its_scope_from_the_signed_contract(catalog):
    route = route_for(catalog["products"][RISK])

    assert route["grant"]["required"] is True
    assert route["grant"]["scope"]["columns"] == sorted(catalog["products"][RISK]["classifications"])
    assert route["grant"]["scope"]["purpose_required"] is True


def test_the_route_answer_states_agents_allowed_and_the_write_tier_as_real_values(catalog):
    client = TestClient(create_catalog_app(catalog))

    risk = client.get(f"/catalog/products/{RISK}/route").json()
    intake = client.get("/catalog/products/accounts.customer-intake/route").json()
    master = client.get("/catalog/products/accounts.account-master/route").json()

    assert risk["agents_allowed"] is True and intake["agents_allowed"] is True and master["agents_allowed"] is False
    assert "agents" not in risk["access"]
    assert risk["write"]["agent_tier"] == "forbidden"
    assert intake["write"]["agent_tier"] == "direct" and intake["write"]["kind"] == "captured"
    assert client.get("/catalog/products/risk-compliance.risk-review-notes/route").json()["write"]["agent_tier"] \
        == "requires_owner_review"


@pytest.mark.parametrize("field, change", [
    (("access", "agents_allowed"), False),
    (("write", "agent_tier"), "direct"),
    (("write", "agent_direct_columns"), ["customer_iri"]),
    (("write", "agent_propose"), True),
    (("classifications", "fraud_score"), "public"),
    (("access", "grant_required"), False),
])
def test_the_catalog_cannot_claim_agents_writes_or_classes_the_domain_did_not_sign(catalog, field, change):
    altered = json.loads(json.dumps(catalog))
    target = altered["products"][RISK]
    if field[0] == "classifications":
        target["classifications"][field[1]] = change
    else:
        target[field[0]][field[1]] = change
    contracts = {d: json.loads(collect(REPO)[f"domains/{d}/contracts.json"]) for d in DOMAINS}

    with pytest.raises(CatalogError, match="differ from the signed contract"):
        check_against_contracts(altered, contracts)


def test_the_catalog_claims_match_the_domain_signed_contracts(catalog):
    contracts = {d: json.loads(collect(REPO)[f"domains/{d}/contracts.json"]) for d in DOMAINS}

    check_against_contracts(catalog, contracts)  # no raise


def test_a_catalog_claim_the_domain_did_not_sign_is_refused(catalog):
    altered = json.loads(json.dumps(catalog))
    altered["products"][RISK]["access"]["default"] = "allow"
    contracts = {d: json.loads(collect(REPO)[f"domains/{d}/contracts.json"]) for d in DOMAINS}

    with pytest.raises(CatalogError, match="differ from the signed contract"):
        check_against_contracts(altered, contracts)


def test_a_bundle_with_an_altered_catalog_refuses_to_start(tmp_path):
    files = collect(REPO)
    catalog = json.loads(files["catalog/products.json"])
    catalog["products"][RISK]["access"]["default"] = "allow"
    files["catalog/products.json"] = json.dumps(catalog).encode()
    key = serialization.load_pem_private_key((KEYS / "fabric.key").read_bytes(), password=None)
    write_bundle(tmp_path / "bundle", files, key, revision=99)

    with pytest.raises(RuntimeError, match="refuses to start"):
        load_verified_catalog(tmp_path / "bundle", KEYS / "anchors")


def test_the_published_bundle_serves_a_verified_catalog():
    bundle = REPO / "platform/fabric/out"
    if not (bundle / "manifest.json").exists():
        pytest.skip("run make fabric-publish first")
    assert len(load_verified_catalog(bundle, KEYS / "anchors")["products"]) == 8


def test_the_catalog_refuses_to_start_without_a_bundle(monkeypatch):
    monkeypatch.delenv("FABRIC_BUNDLE_DIR", raising=False)

    with pytest.raises(RuntimeError, match="FABRIC_BUNDLE_DIR is required"):
        get_app()


def test_the_pre_fabric_discovery_portal_is_marked_fabric_before():
    head = (REPO / "platform/discovery/backend/main.py").read_text().splitlines()[:3]

    assert any(line.startswith("# fabric-before:") for line in head)
    assert "platform/fabric/catalog_app.py" in "\n".join(head)

