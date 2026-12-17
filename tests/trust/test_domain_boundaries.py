"""One boundary per domain (fabric F1). A boundary serves only its own domain's products, and refuses every other
product on every route with the same 404, so it does not confirm that another domain's product exists."""

from fastapi.testclient import TestClient


NOT_SERVED = "this boundary does not serve this product"
ACCOUNTS_PRODUCT = "accounts.account-master"
RISK_PRODUCT = "risk-compliance.risk-scores"
ALL_DOMAINS = ["accounts", "counterparties", "market-data", "risk-compliance", "transactions"]


def test_each_boundary_loads_only_its_own_domains_products(stack):
    for domain in ALL_DOMAINS:
        products = stack.apps[domain].state.services.products
        assert products, f"{domain} has no products"
        assert {p["domain"] for p in products.values()} == {domain}


def test_a_risk_boundary_refuses_an_accounts_read_with_the_same_404_as_an_unknown_product(stack):
    # Straight to the risk-compliance boundary (the router would send the accounts product to its owner instead).
    client = TestClient(stack.apps["risk-compliance"], base_url="https://boundary:8443", raise_server_exceptions=False)
    headers = stack.headers(stack.token("analyst@chakra.fintech", roles=["risk_analyst"]))
    foreign = client.get(f"/products/{ACCOUNTS_PRODUCT}/rows?columns=account_id&purpose=x", headers=headers)
    unknown = client.get("/products/risk-compliance.no-such-product/rows?columns=x&purpose=x", headers=headers)

    assert foreign.status_code == 404
    assert foreign.json()["detail"] == NOT_SERVED
    assert unknown.status_code == 404


def test_a_risk_boundary_answers_for_no_other_domains_product_on_any_route(stack):
    """Sent straight to the risk-compliance boundary's app (not through the router), an accounts product is refused on
    every product route. Nothing reaches the grant or the policy for it."""
    app = stack.apps["risk-compliance"]
    client = TestClient(app, base_url="https://boundary:8443", raise_server_exceptions=False)
    headers = stack.headers(stack.token("owner@accounts", roles=["data_owner"], owns=["accounts-domain"]))
    p = ACCOUNTS_PRODUCT
    calls = [
        client.get(f"/products/{p}/rows?columns=account_id&purpose=x", headers=headers),
        client.get(f"/products/{p}/aggregates?group_by=account_id&purpose=x", headers=headers),
        client.post(f"/products/{p}/sparql?purpose=x", json={"query": "SELECT * WHERE { ?s ?p ?o }"}, headers=headers),
        client.post(f"/products/{p}/writes", json={"rows": [{"account_id": "A"}]}, headers=headers),
        client.post(f"/products/{p}/proposals", json={"payload": "x"}, headers=headers),
        client.get(f"/products/{p}/proposals/prop_missing", headers=headers),
        client.post(f"/products/{p}/rollback", json={"reason": "x"}, headers=headers),
        client.post(f"/products/{p}/consent-proposals", json={"rows": [{"account_id": "A"}]}, headers=headers),
    ]
    for r in calls:
        assert r.status_code == 404, (r.request.url, r.status_code, r.text)
        assert r.json()["detail"] == NOT_SERVED, (r.request.url, r.text)
