"""Per-domain writer keys (fabric F1): a domain's boundary signs only its own domain's products.

Needs `make trust-keys` (it creates the per-domain keys and the signed fixtures), as the trust tests do.
"""

import json
import sys
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization

REPO = Path(__file__).resolve().parents[2]
for entry in (REPO, REPO / "platform"):
    if str(entry) not in sys.path:
        sys.path.insert(0, str(entry))

from lineage.attest import build_statement, sign_envelope  # noqa: E402
from lineage.producers import PRODUCERS  # noqa: E402
from lineage.trust import load_trust, verify_product  # noqa: E402
from shared.identity.spiffe import boundary_signer, boundary_spiffe_id  # noqa: E402

KEYS = REPO / "platform/lineage/keys"
TRUST = REPO / "platform/lineage/trust-config"
ACCOUNTS_PRODUCT = "accounts.customer-intake"


def _private_key(key_name: str):
    return serialization.load_pem_private_key((KEYS / f"{key_name}.key").read_bytes(), password=None)


def test_each_domain_boundary_has_its_own_signing_identity():
    assert boundary_signer("accounts") == ("accounts-boundary", "spiffe://chakracommerce.com/ns/accounts/sa/boundary")
    assert boundary_signer("risk-compliance")[0] == "risk-compliance-boundary"
    assert boundary_spiffe_id("transactions") == "spiffe://chakracommerce.com/ns/transactions/sa/boundary"


def test_written_products_name_their_own_domains_signer_in_the_trust_config():
    trust = json.loads((TRUST / "producers.json").read_text())["products"]
    assert trust[ACCOUNTS_PRODUCT]["public_key"] == "accounts-boundary.pub"
    assert trust[ACCOUNTS_PRODUCT]["producer"] == boundary_signer("accounts")[1]
    assert trust["risk-compliance.risk-scores"]["public_key"] == "risk-compliance-boundary.pub"


def test_a_risk_compliance_signature_does_not_verify_an_accounts_product(tmp_path):
    """The risk-compliance boundary's key signs a statement for the accounts product, with the accounts product's own
    name and digest. The trust config expects the accounts boundary's key, so the statement is refused."""
    snapshot = (REPO / "platform/boundary/fixtures" / f"{ACCOUNTS_PRODUCT}.json").read_bytes()
    keyid, producer = boundary_signer("risk-compliance")
    statement = build_statement(ACCOUNTS_PRODUCT, snapshot, producer, "test", [])
    envelope = sign_envelope(statement, _private_key(keyid), keyid)
    (tmp_path / f"{ACCOUNTS_PRODUCT}.dsse.json").write_text(json.dumps(envelope))

    trust = load_trust(TRUST)

    assert verify_product(ACCOUNTS_PRODUCT, snapshot, tmp_path, trust) is False


def test_the_accounts_signature_verifies_its_own_product(tmp_path):
    """Built in a temporary directory: the repo's attestations are rewritten by the trust tests' direct writes."""
    snapshot = (REPO / "platform/boundary/fixtures" / f"{ACCOUNTS_PRODUCT}.json").read_bytes()
    keyid, producer = boundary_signer("accounts")
    statement = build_statement(ACCOUNTS_PRODUCT, snapshot, producer, "test", [])
    envelope = sign_envelope(statement, _private_key(keyid), keyid)
    (tmp_path / f"{ACCOUNTS_PRODUCT}.dsse.json").write_text(json.dumps(envelope))

    assert verify_product(ACCOUNTS_PRODUCT, snapshot, tmp_path, load_trust(TRUST)) is True


@pytest.mark.parametrize("product", sorted(PRODUCERS))
def test_every_producer_key_is_present_for_its_product(product):
    key_name, _ = PRODUCERS[product]
    assert (KEYS / f"{key_name}.key").exists()
