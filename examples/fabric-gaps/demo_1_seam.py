"""F7 demo 1, the seam: one cross-domain agent question, discovered through the fabric.

Before: an agent asked the portal, which answered from its YAML and named no boundary. Nothing said which boundary to
ask, and nothing was signed.
After:  the agent asks the fabric's catalog, which answers from the verified bundle and names the owning boundary for
        each product. It reads risk scores from the risk boundary (allowed), asks the accounts boundary for account facts
        with its own delegated token (refused: policy does not show personal data to a delegated read), and proposes a
        review note to the risk boundary (the write). The fabric serves no rows. The evidence log shows the whole chain
        for the person, both decisions included, from metadata only.
"""

import tempfile
from pathlib import Path

from fastapi.testclient import TestClient

from _common import ANCHORS, fabric_key, ok, publish, section, show
from fabric.catalog_app import create_catalog_app, load_verified_catalog
from fabric.evidence import EvidenceLog
from shared.testing.harness import AGENT_SPIFFE_ID, open_proposal_stack

ANALYST = "risk.analyst@chakra.fintech"
ROLES = ["risk_analyst"]
RISK = "risk-compliance.risk-scores"
ACCOUNTS = "accounts.account-master"
NOTES = "risk-compliance.risk-review-notes"
CUSTOMER = ("https://chakracommerce.com/customer#"
            "48b31b90c7a67e7c08b6ddbb4265d2987aef9c19dbbb1aa3171880347b282339")
PURPOSE = "risk-review"


def note(note_id: str = "RN-7001") -> str:
    return f'''@prefix fintech: <https://chakracommerce.com/ontology/fintech/> .
@prefix xsd: <http://www.w3.org/2001/XMLSchema#> .
<https://chakracommerce.com/ontology/fintech/review/{note_id}> a fintech:ReviewNote ;
  fintech:noteId "{note_id}" ;
  fintech:forCustomer <{CUSTOMER}> ;
  fintech:riskBand "high" ;
  fintech:reviewedNote "Re-score before the next decision." ;
  fintech:sourceSystem "{AGENT_SPIFFE_ID}" ;
  fintech:sourceIngestionTime "2026-11-20T10:00:00Z"^^xsd:dateTime .
'''


def main() -> None:
    section("Seam: one cross-domain question, discovered through the fabric")
    with tempfile.TemporaryDirectory(prefix="fabric-seam-") as tmp:
        tmp = Path(tmp)
        bundle = publish(tmp)
        catalog = load_verified_catalog(bundle, ANCHORS)
        discovery = TestClient(create_catalog_app(catalog))

        show("before", "the portal: products from its YAML, no route, nothing signed")
        routes = {}
        for product in (RISK, ACCOUNTS):
            routes[product] = discovery.get(f"/catalog/products/{product}/route").json()
            show("discovered", f"{product} -> {routes[product]['boundary']} at {routes[product]['read_path']}")
        assert routes[RISK]["boundary"] == "boundary-risk-compliance"
        assert routes[ACCOUNTS]["boundary"] == "boundary-accounts"
        ok("the fabric names the owning boundary for each product, from the verified bundle")

        with open_proposal_stack(tmp / "stack") as stack:
            stack.grants.create(subject=ANALYST, workload_spiffe_id=AGENT_SPIFFE_ID, product_id=RISK,
                                columns=["customer_iri", "risk_band", "scored_at"], purpose=PURPOSE,
                                expires_at=stack.now.replace(year=stack.now.year + 1))
            stack.grants.create(subject=ANALYST, workload_spiffe_id=AGENT_SPIFFE_ID, product_id=ACCOUNTS,
                                columns=["account_id"], purpose=PURPOSE,
                                expires_at=stack.now.replace(year=stack.now.year + 1))
            stack.grants.create(subject=ANALYST, workload_spiffe_id=AGENT_SPIFFE_ID, product_id=NOTES,
                                columns=[], purpose="propose", expires_at=stack.now.replace(year=stack.now.year + 1))
            headers = stack.delegated_headers(ANALYST, ROLES, [AGENT_SPIFFE_ID])

            risk = stack.boundary().get(
                f"/products/{RISK}/rows?columns=customer_iri,risk_band,scored_at&purpose={PURPOSE}", headers=headers)
            assert risk.status_code == 200, risk.text
            digest = risk.json()["snapshot_sha256"]
            show("read risk scores", f"200, snapshot {digest[:12]}... (risk boundary)")

            accounts_headers = stack.delegated_headers(ANALYST, ROLES, [AGENT_SPIFFE_ID], domain="accounts")
            accounts = stack.boundary().get(
                f"/products/{ACCOUNTS}/rows?columns=account_id&purpose={PURPOSE}", headers=accounts_headers)
            assert accounts.status_code == 403, accounts.status_code
            show("read account facts", f"{accounts.status_code}: {accounts.json()['detail']} (accounts boundary)")

            # A delegated token is single use (replay protection), so the write gets its own.
            write_headers = stack.delegated_headers(ANALYST, ROLES, [AGENT_SPIFFE_ID])
            proposal = stack.boundary().post(
                f"/products/{NOTES}/proposals",
                json={"format": "turtle", "payload": note(), "derived_from": [digest]}, headers=write_headers)
            assert proposal.status_code == 201, proposal.text
            show("write", "review note proposed to the risk boundary (201, awaiting the owner)")
            records = list(stack.audit_records)

        ok("the agent read risk scores, was refused personal account data by its owning boundary, and proposed a note")

        log = EvidenceLog(tmp / "evidence")
        log.ingest([(f"audit-{i}", record) for i, record in enumerate(records)])
        assert log.verify(fabric_key().public_key())["ok"]
        chain = log.query(subject=ANALYST)
        assert chain, "no evidence for the person"
        assert {"allow", "deny"} <= {e.get("decision") for e in chain}, "both decisions belong in the chain"
        for entry in chain:
            show("evidence", f"#{entry['seq']} {entry.get('decision')} {entry.get('product')}")
        assert all("rows" not in entry for entry in chain)
        ok(f"the fabric's evidence shows the whole chain for {ANALYST}: {len(chain)} records, metadata only")


if __name__ == "__main__":
    main()
